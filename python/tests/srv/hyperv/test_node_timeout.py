# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import threading
import unittest
from unittest.mock import patch

from python.srv.plugins.hyperv import hyperv
from python.srv.plugins.hyperv.hyperv import HyperVError, HyperVNode
from python.srv.services import discovery


class NodeSnapshotTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        timeout = patch.object(hyperv, "NODE_SNAPSHOT_TIMEOUT_SECONDS", 0.3)
        timeout.start()
        self.addCleanup(timeout.stop)

    def _node(self, hung: set[str], failing: set[str] = frozenset()) -> HyperVNode:
        node = HyperVNode("hv.example.test", "user", "secret")
        node._nodes = ["NODE-A", "NODE-B"]

        def snapshot(name: str):
            if name in failing:
                raise HyperVError(f"{name} refused the connection")
            if name in hung:
                self.release.wait(5)
            record = {
                "host": {**node._host_record(name, {"name": name}), "status": "connected"},
                "virtual_machines": [{"vm_id": f"vm-{name}", "name": f"vm-{name}"}],
                "disks": [],
                "network_adapters": [],
            }
            with node._lock:
                node._snapshots[name.lower()] = record
            return record

        node._node_snapshot = snapshot
        return node

    def test_a_node_that_does_not_answer_is_unavailable_and_the_rest_still_lists(self) -> None:
        node = self._node(hung={"NODE-B"})

        with self.assertLogs(hyperv.logger, level="WARNING"):
            hosts = node.list_hosts()
        vms = node.get_inventory()["virtual_machines"]

        self.assertEqual([(host["name"], host["status"]) for host in hosts], [("NODE-A", "connected"), ("NODE-B", "unavailable")])
        self.assertEqual([vm["vm_id"] for vm in vms], ["vm-NODE-A"])

    def test_a_node_that_had_many_vms_at_the_last_scan_may_take_longer(self) -> None:
        node = self._node(hung={"NODE-B"})
        node.known_vm_counts = {"node-b": 30}
        threading.Timer(0.5, self.release.set).start()

        with patch.object(hyperv, "NODE_SNAPSHOT_SECONDS_PER_VM", 0.1):
            hosts = node.list_hosts()

        self.assertEqual([host["status"] for host in hosts], ["connected", "connected"])

    def test_no_node_answering_is_an_error_instead_of_a_hang(self) -> None:
        node = self._node(hung={"NODE-A", "NODE-B"})

        with self.assertRaisesRegex(HyperVError, "No Hyper-V node of hv.example.test listed its VMs"):
            node.list_hosts()

    def test_a_node_that_fails_still_fails_the_listing(self) -> None:
        node = self._node(hung=set(), failing={"NODE-B"})

        with self.assertRaisesRegex(HyperVError, "NODE-B refused the connection"):
            node.list_hosts()


class NodeSnapshotLimitTests(unittest.TestCase):
    def test_each_vm_a_node_had_at_the_last_scan_gives_it_two_seconds_more(self) -> None:
        node = HyperVNode("hv.example.test", "user", "secret")
        node.known_vm_counts = {"node-a": 10, "node-b": 40}

        self.assertEqual(node._snapshot_limit(["NODE-A"]), 110)
        self.assertEqual(node._snapshot_limit(["NODE-A", "NODE-B"]), 170)
        self.assertEqual(node._snapshot_limit(["NODE-C"]), 90)

    def test_the_counts_come_from_the_vms_of_the_inventory_last_scan(self) -> None:
        resources = {
            ("virtual_machine", "vm-1"): {"payload": {"host_name": "NODE-A"}},
            ("virtual_machine", "vm-2"): {"payload": {"host_name": "node-a"}},
            ("virtual_machine", "vm-3"): {"payload": {"host_name": "NODE-B"}},
            ("virtual_machine", "vm-4"): {"payload": {}},
            ("virtual_disk", "vm-1:disk"): {"payload": {"host_name": "NODE-A"}},
        }

        with patch.dict(discovery.RESOURCES_BY_HV, {"inv-1": resources}):
            self.assertEqual(discovery._known_vm_counts("inv-1"), {"node-a": 2, "node-b": 1})
            self.assertEqual(discovery._known_vm_counts("inv-2"), {})


if __name__ == "__main__":
    unittest.main()
