# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest

from python.srv.core.mongo_db_wrapper import RESOURCES_BY_HV
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import restore_targets

CSV = "C:\\ClusterStorage\\Volume1"
GIB = 1 << 30


def _host(name: str, capacity: dict[str, dict]) -> dict:
    return {
        "resource_type": "host",
        "external_id": name,
        "name": name,
        "payload": {"datastores": sorted(capacity), "datastore_capacity": capacity, "status": "connected"},
    }


def _volume(free: int, capacity: int, shared: bool) -> dict:
    return {"capacity_bytes": capacity, "free_bytes": free, "shared": shared}


class NodeLocalDatastoreTests(unittest.TestCase):
    def setUp(self) -> None:
        RESOURCES_BY_HV.clear()
        self.addCleanup(RESOURCES_BY_HV.clear)
        RESOURCES_BY_HV["inv"] = {
            ("host", "node-a"): _host(
                "node-a",
                {"C:": _volume(60 * GIB, 80 * GIB, False), "F:": _volume(66 << 20, 2 * GIB, False), CSV: _volume(145 * GIB, 150 * GIB, True)},
            ),
            ("host", "node-b"): _host(
                "node-b",
                {"C:": _volume(15 * GIB, 80 * GIB, False), "F:": _volume(2 * GIB, 2 * GIB, False), CSV: _volume(145 * GIB, 150 * GIB, True)},
            ),
        }

    def datastores(self) -> dict[str, dict]:
        return {item["id"]: item for item in restore_targets._build_restore_target_datastores("inv")}

    def resolve(self, identifier: str, host: str) -> dict:
        return restore_targets._resolve_restore_target_datastore("inv", identifier, host={"name": host, "external_id": host, "payload": {}})

    def test_a_volume_each_node_has_of_its_own_is_a_datastore_of_that_node_with_its_own_free_space(self) -> None:
        datastores = self.datastores()

        self.assertEqual(datastores["inv::host::node-a::datastore::F:"]["host_ids"], ["node-a"])
        self.assertEqual(datastores["inv::host::node-a::datastore::F:"]["free_bytes"], 66 << 20)
        self.assertEqual(datastores["inv::host::node-b::datastore::F:"]["host_ids"], ["node-b"])
        self.assertEqual(datastores["inv::host::node-b::datastore::F:"]["free_bytes"], 2 * GIB)
        self.assertEqual(datastores["inv::host::node-a::datastore::C:"]["free_bytes"], 60 * GIB)
        self.assertEqual(datastores["inv::host::node-b::datastore::C:"]["free_bytes"], 15 * GIB)
        self.assertNotIn("inv::datastore::F:", datastores)

    def test_the_volume_the_nodes_share_stays_one_datastore_of_both(self) -> None:
        shared = self.datastores()[f"inv::datastore::{CSV}"]

        self.assertEqual(shared["host_ids"], ["node-a", "node-b"])
        self.assertEqual(shared["free_bytes"], 145 * GIB)

    def test_each_host_names_its_own_local_volumes_and_the_shared_one(self) -> None:
        hosts = {host["id"]: host for host in restore_targets._build_restore_target_hosts("inv")}

        self.assertEqual(
            hosts["node-a"]["datastore_ids"],
            ["inv::host::node-a::datastore::C:", f"inv::datastore::{CSV}", "inv::host::node-a::datastore::F:"],
        )
        self.assertEqual(
            hosts["node-b"]["datastore_ids"],
            ["inv::host::node-b::datastore::C:", f"inv::datastore::{CSV}", "inv::host::node-b::datastore::F:"],
        )
        self.assertTrue(set(hosts["node-a"]["datastore_ids"]) <= set(self.datastores()))

    def test_a_volume_given_by_name_is_the_one_of_the_chosen_node(self) -> None:
        self.assertEqual(self.resolve("F:", "node-a")["free_bytes"], 66 << 20)
        self.assertEqual(self.resolve("f:", "node-b")["free_bytes"], 2 * GIB)

    def test_the_old_shared_id_of_a_local_volume_is_still_taken_for_the_chosen_node(self) -> None:
        self.assertEqual(self.resolve("inv::datastore::F:", "node-a")["id"], "inv::host::node-a::datastore::F:")
        self.assertEqual(self.resolve("inv::datastore::F:", "node-b")["id"], "inv::host::node-b::datastore::F:")

    def test_another_nodes_volume_given_by_its_id_is_the_volume_of_that_name_on_the_chosen_node(self) -> None:
        self.assertEqual(self.resolve("inv::host::node-b::datastore::F:", "node-a")["id"], "inv::host::node-a::datastore::F:")

    def test_a_node_without_a_volume_of_that_name_is_refused(self) -> None:
        RESOURCES_BY_HV["inv"][("host", "node-c")] = _host("node-c", {CSV: _volume(145 * GIB, 150 * GIB, True)})

        for identifier in ("inv::host::node-a::datastore::F:", "inv::datastore::F:", "F:"):
            with self.assertRaises(ApiError) as raised:
                self.resolve(identifier, "node-c")

            self.assertEqual((raised.exception.status_code, raised.exception.code), (404, "datastore_not_found"))
            self.assertEqual(raised.exception.message, "Target datastore is not available on the selected host")

    def test_an_unknown_volume_is_refused_as_not_in_the_inventory(self) -> None:
        with self.assertRaises(ApiError) as raised:
            self.resolve("inv::host::node-a::datastore::Z:", "node-a")

        self.assertEqual(raised.exception.message, "Target datastore not found in inventory inv: inv::host::node-a::datastore::Z:")

    def test_the_space_check_reads_the_chosen_nodes_volume(self) -> None:
        disks = [{"capacity_bytes": GIB, "used_bytes": 200 << 20, "provisioning": "dynamic"}]

        restore_targets._ensure_restore_target_capacity(disks, self.resolve("F:", "node-b"), "new_vm")
        with self.assertRaises(ApiError) as raised:
            restore_targets._ensure_restore_target_capacity(disks, self.resolve("F:", "node-a"), "new_vm")

        self.assertEqual(raised.exception.code, "insufficient_datastore_space")
        self.assertIn("'F:'", raised.exception.message)


class DatastoreIdsKeptTests(unittest.TestCase):
    def setUp(self) -> None:
        RESOURCES_BY_HV.clear()
        self.addCleanup(RESOURCES_BY_HV.clear)

    def ids(self) -> list[str]:
        return [item["id"] for item in restore_targets._build_restore_target_datastores("inv")]

    def test_a_standalone_host_keeps_the_plain_id_of_its_local_volumes(self) -> None:
        RESOURCES_BY_HV["inv"] = {("host", "hv-01"): _host("hv-01", {"C:": _volume(10 * GIB, 80 * GIB, False)})}

        self.assertEqual(self.ids(), ["inv::datastore::C:"])

    def test_datastores_without_a_shared_figure_keep_one_entry_of_all_their_hosts(self) -> None:
        figure = {"capacity_bytes": 100 * GIB, "free_bytes": 40 * GIB}
        RESOURCES_BY_HV["inv"] = {
            ("host", "esx-01"): _host("esx-01", {"ds-shared": figure}),
            ("host", "esx-02"): _host("esx-02", {"ds-shared": figure}),
        }

        datastores = restore_targets._build_restore_target_datastores("inv")

        self.assertEqual([(item["id"], item["host_ids"]) for item in datastores], [("inv::datastore::ds-shared", ["esx-01", "esx-02"])])

    def test_a_local_volume_only_one_node_has_keeps_the_plain_id(self) -> None:
        RESOURCES_BY_HV["inv"] = {
            ("host", "node-a"): _host("node-a", {"C:": _volume(1, 2, False), "E:": _volume(1, 2, False)}),
            ("host", "node-b"): _host("node-b", {"C:": _volume(1, 2, False)}),
        }

        self.assertEqual(
            self.ids(),
            ["inv::host::node-a::datastore::C:", "inv::host::node-b::datastore::C:", "inv::datastore::E:"],
        )


if __name__ == "__main__":
    unittest.main()
