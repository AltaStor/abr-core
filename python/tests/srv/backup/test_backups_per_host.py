# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The task pool counts the backups of VMs per host instead of against MAX_CONCURRENT_BACKUPS, which is for backup
copies."""

from __future__ import annotations

import unittest
from concurrent.futures import Future
from unittest.mock import patch

from python.srv.core import task_pool as tp_mod

INVENTORIES = {
    "hv": {"id": "hv", "kind": "hyper-v"},
    "vc": {"id": "vc", "kind": "vcenter"},
    "pve": {"id": "pve", "kind": "proxmox-ve"},
}
VMS = {
    inventory: {
        ("virtual_machine", f"vm-{node}{number}"): {"payload": {"host_name": f"NODE-{node.upper()}"}}
        for node in "ab"
        for number in range(1, 5)
    }
    for inventory in ("hv", "pve", "vc")
}


def _backup(task_id: str, vm: str, inventory: str = "hv", **parameters) -> dict:
    task = {"id": task_id, "task_type": "backup", "hypervisor_id": inventory, "resource_external_id": vm}
    return {**task, "parameters": parameters} if parameters else task


class BackupsPerHostTest(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(tp_mod.HYPERVISORS, INVENTORIES, clear=True))
        self.enterContext(patch.dict(tp_mod.RESOURCES_BY_HV, VMS, clear=True))
        self.enterContext(
            patch.dict("os.environ", {"ALTASTOR_HYPERV_BACKUPS_PER_HOST": "2", "ALTASTOR_VSPHERE_BACKUPS_PER_HOST": "2"})
        )

    def _dispatch(self, queued: list[dict], *, workers: int = 4, running: list[dict] | None = None) -> list[str]:
        by_id = {task["id"]: task for task in queued}
        self.enterContext(patch.object(tp_mod, "load_queued_tasks", lambda limit=None: list(queued)))
        self.enterContext(patch.object(tp_mod, "claim_task", lambda task_id: {**by_id[task_id], "status": "running"}))
        self.enterContext(patch.object(tp_mod, "_refresh_backup_decision", lambda task: task))
        pool = tp_mod.TaskProcessPool(worker_count=workers, max_concurrent_backups=1)
        dispatched: list[str] = []

        def submit(task: dict) -> None:
            # The bookkeeping of a real dispatch, without a worker.
            future: Future = Future()
            pool._futures[future] = (task["id"], task["task_type"], tp_mod.vm_key_for_task(task))
            host_key = tp_mod.host_key_for_task(task)
            if host_key is not None:
                pool._backup_hosts[future] = host_key
            dispatched.append(task["id"])

        pool._submit_claimed_task = submit  # type: ignore[method-assign]
        for task in running or []:
            submit(task)
        dispatched.clear()
        pool._dispatch_available_work()
        return dispatched

    def test_two_backups_run_on_one_host_while_the_server_runs_one_backup_at_a_time(self) -> None:
        queued = [_backup("b1", "vm-a1"), _backup("b2", "vm-a2"), _backup("b3", "vm-a3")]

        self.assertEqual(self._dispatch(queued), ["b1", "b2"])

    def test_a_backup_on_another_host_runs_while_the_first_host_is_full(self) -> None:
        running = [_backup("b1", "vm-a1"), _backup("b2", "vm-a2")]

        self.assertEqual(self._dispatch([_backup("b3", "vm-a3"), _backup("b4", "vm-b1")], running=running), ["b4"])

    def test_hyperv_backups_do_not_hold_a_backup_copy(self) -> None:
        running = [_backup("b1", "vm-a1"), _backup("b2", "vm-b1")]
        queued = [_backup("c1", "vm-a2", copy_job=True), _backup("c2", "vm-a3", copy_job=True)]

        self.assertEqual(self._dispatch(queued, running=running), ["c1"])

    def test_two_vsphere_backups_run_on_each_esxi_host(self) -> None:
        queued = [_backup(f"{node}{number}", f"vm-{node}{number}", "vc") for node in "ab" for number in (1, 2, 3)]

        self.assertEqual(tp_mod.host_key_for_task(queued[0]), ("vc", "node-a"))
        self.assertEqual(self._dispatch(queued, workers=6), ["a1", "a2", "b1", "b2"])

    def test_the_vsphere_setting_sets_how_many_run_on_one_esxi_host(self) -> None:
        queued = [_backup("v1", "vm-a1", "vc"), _backup("v2", "vm-a2", "vc"), _backup("v3", "vm-b1", "vc")]

        with patch.dict("os.environ", {"ALTASTOR_VSPHERE_BACKUPS_PER_HOST": "1"}):
            self.assertEqual(self._dispatch(queued), ["v1", "v3"])

    def test_backups_on_hosts_and_a_backup_copy_together_leave_a_worker_free(self) -> None:
        copy = _backup("c1", "vm-a4", copy_job=True)
        restore = {"id": "r1", "task_type": "restore"}
        running = [_backup("v1", "vm-a1", "vc"), _backup("v2", "vm-b1", "vc"), _backup("v3", "vm-a2", "vc")]

        self.assertEqual(self._dispatch([copy, restore], running=running), ["r1"])
        self.assertEqual(self._dispatch([_backup("v4", "vm-b2", "vc"), restore], running=[copy, *running[:2]]), ["r1"])

    def test_backups_on_hosts_leave_a_worker_for_restores(self) -> None:
        queued = [
            _backup("b1", "vm-a1"),
            _backup("b2", "vm-a2"),
            _backup("b3", "vm-b1"),
            _backup("b4", "vm-b2"),
            {"id": "r1", "task_type": "restore"},
        ]

        self.assertEqual(self._dispatch(queued), ["b1", "b2", "b3", "r1"])

    def test_a_single_worker_still_runs_a_backup_on_a_host(self) -> None:
        self.assertEqual(self._dispatch([_backup("b1", "vm-a1"), _backup("b2", "vm-a2")], workers=1), ["b1"])

    def test_a_vm_the_scan_placed_on_no_node_counts_with_its_inventory(self) -> None:
        self.assertEqual(tp_mod.host_key_for_task(_backup("b1", "vm-new")), ("hv", ""))
        self.assertEqual(tp_mod.host_key_for_task(_backup("b2", "vm-a1")), ("hv", "node-a"))
        self.assertEqual(tp_mod.host_key_for_task(_backup("v1", "vm-1", inventory="vc")), ("vc", ""))

    def test_the_setting_sets_how_many_run_on_one_host(self) -> None:
        queued = [_backup("b1", "vm-a1"), _backup("b2", "vm-a2"), _backup("b3", "vm-a3")]

        with patch.dict("os.environ", {"ALTASTOR_HYPERV_BACKUPS_PER_HOST": "1"}):
            self.assertEqual(self._dispatch(queued), ["b1"])

    def test_proxmox_ve_backups_run_one_at_a_time_on_each_node(self) -> None:
        queued = [_backup("p1", "vm-a1", "pve"), _backup("p2", "vm-a2", "pve"), _backup("p3", "vm-b1", "pve")]

        self.assertEqual(self._dispatch(queued), ["p1", "p3"])
        self.assertEqual(tp_mod.host_key_for_task(queued[0]), ("pve", "node-a"))

    def test_the_hyperv_setting_does_not_let_more_run_on_a_proxmox_ve_node(self) -> None:
        queued = [_backup("p1", "vm-a1", "pve"), _backup("p2", "vm-a2", "pve")]

        with patch.dict("os.environ", {"ALTASTOR_HYPERV_BACKUPS_PER_HOST": "3"}):
            self.assertEqual(self._dispatch(queued), ["p1"])

    def test_proxmox_ve_backups_do_not_hold_a_backup_copy(self) -> None:
        running = [_backup("p1", "vm-a1", "pve")]
        copies = [_backup(f"c{number}", f"vm-a{number}", "pve", copy_job=True) for number in (2, 3)]
        queued = [copies[0], _backup("p2", "vm-b1", "pve"), copies[1]]

        self.assertEqual(self._dispatch(queued, running=running), ["c2", "p2"])

    def test_a_backup_copy_counts_against_the_servers_backups(self) -> None:
        copies = [_backup("c1", "vm-a1", "pve", copy_job=True), _backup("c2", "vm-b1", "hv", copy_job=True)]

        self.assertEqual([tp_mod.host_key_for_task(copy) for copy in copies], [None, None])
        self.assertEqual(self._dispatch(copies), ["c1"])

    def test_a_finished_backup_frees_its_place_on_the_host(self) -> None:
        pool = tp_mod.TaskProcessPool(worker_count=4, max_concurrent_backups=1)
        future: Future = Future()
        pool._futures[future] = ("b1", "backup", ("hv", "vm-a1"))
        pool._backup_hosts[future] = ("hv", "node-a")
        future.set_result({"status": "completed"})

        with patch.object(tp_mod, "TASKS", {}), patch.object(pool, "_finish_task"):
            pool._complete_task(future)

        self.assertEqual(pool._capacity_snapshot()[3], {})


if __name__ == "__main__":
    unittest.main()
