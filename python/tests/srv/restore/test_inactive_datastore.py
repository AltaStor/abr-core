# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest

from python.srv.core.mongo_db_wrapper import RESOURCES_BY_HV
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import restore_targets


def _host(name: str, capacity: dict[str, dict]) -> dict:
    return {
        "resource_type": "host",
        "external_id": name,
        "name": name,
        "payload": {"datastores": sorted(capacity), "datastore_capacity": capacity, "status": "connected"},
    }


class InactiveDatastoreTests(unittest.TestCase):
    def setUp(self) -> None:
        RESOURCES_BY_HV.clear()
        self.addCleanup(RESOURCES_BY_HV.clear)
        inactive = {"capacity_bytes": 0, "free_bytes": 0, "active": False}
        active = {"capacity_bytes": 100 << 30, "free_bytes": 70 << 30, "active": True}
        RESOURCES_BY_HV["inv"] = {
            ("host", "node1"): _host("node1", {"et-ina": inactive, "local-lvm": active, "shared-nfs": inactive}),
            ("host", "node2"): _host("node2", {"shared-nfs": active}),
            ("host", "esx-01"): _host("esx-01", {"ds-01": {"capacity_bytes": 100 << 30, "free_bytes": 0}}),
        }

    def resolve(self, name: str, host: str) -> dict:
        return restore_targets._resolve_restore_target_datastore("inv", name, host={"name": host, "external_id": host, "payload": {}})

    def test_a_storage_that_is_not_active_on_the_node_is_refused_naming_it_and_the_node(self) -> None:
        with self.assertRaises(ApiError) as raised:
            self.resolve("et-ina", "node1")

        self.assertEqual((raised.exception.status_code, raised.exception.code), (409, "datastore_inactive"))
        self.assertEqual(
            raised.exception.message,
            "Storage et-ina is not active on node node1: mount or enable it there, run abr inventory rescan, or pick "
            "another storage",
        )
        self.assertEqual(raised.exception.details, {"host": "node1", "datastore": "et-ina"})

    def test_a_shared_storage_is_refused_only_on_the_node_where_it_is_not_active(self) -> None:
        with self.assertRaises(ApiError):
            self.resolve("shared-nfs", "node1")

        self.assertEqual(self.resolve("shared-nfs", "node2")["inactive_host_ids"], ["node1"])

    def test_an_active_storage_and_one_without_an_activity_figure_are_taken_as_before(self) -> None:
        self.assertEqual(self.resolve("local-lvm", "node1")["name"], "local-lvm")
        self.assertEqual(self.resolve("ds-01", "esx-01")["inactive_host_ids"], [])


if __name__ == "__main__":
    unittest.main()
