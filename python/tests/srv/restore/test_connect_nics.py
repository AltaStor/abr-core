# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest

from python.srv.api.schemas import CONNECT_NICS, StartRestoreRequest
from python.srv.plugins.vcenter.vcenter_restore import _restored_adapters
from python.srv.services.engine import restore_request

POINT = {"id": "rp-1"}
ADAPTERS = [
    {"label": "Network adapter 1", "network": "VM Network", "connected": True},
    {"label": "Network adapter 2", "network": "Backup", "connected": False},
]


def normalized(**fields: object) -> bool:
    return restore_request._normalize_restore_request_payload({"point_id": "rp-1", **fields}, POINT)["connect_nics"]


class RequestTests(unittest.TestCase):
    def test_null_connects_as_when_the_field_is_left_out(self) -> None:
        self.assertIs(normalized(), True)
        self.assertIs(normalized(connect_nics=None), True)
        self.assertIs(normalized(options={"connect_nics": None}), True)

    def test_false_and_true_are_kept(self) -> None:
        self.assertIs(normalized(connect_nics=False), False)
        self.assertIs(normalized(connect_nics=True), True)
        self.assertIs(normalized(options={"connect_nics": False}), False)

    def test_the_options_field_wins_and_its_null_falls_back_to_the_flat_one(self) -> None:
        self.assertIs(normalized(connect_nics=True, options={"connect_nics": False}), False)
        self.assertIs(normalized(connect_nics=False, options={"connect_nics": None}), False)

    def test_an_explicit_null_passes_the_api_model_and_still_connects(self) -> None:
        payload = StartRestoreRequest(point_id="rp-1", connect_nics=None).model_dump(exclude_unset=True)

        self.assertIn("connect_nics", payload)
        self.assertIs(restore_request._normalize_restore_request_payload(payload, POINT)["connect_nics"], True)

    def test_the_api_text_says_false_is_for_a_new_vm(self) -> None:
        self.assertIn("false leaves them disconnected on a restore as a new VM", CONNECT_NICS)
        self.assertIn("an in-place restore puts them back as the restore point records them", CONNECT_NICS)


class VsphereAdapterTests(unittest.TestCase):
    def config(self) -> dict:
        return {"network_adapters": [dict(adapter) for adapter in ADAPTERS]}

    def test_an_in_place_restore_keeps_the_adapters_of_the_point_with_false(self) -> None:
        self.assertIsNone(_restored_adapters(self.config(), {"connect_nics": False}, in_place=True))

    def test_an_in_place_restore_with_its_own_networks_mapped_keeps_each_adapter_as_the_point_records_it(self) -> None:
        parameters = {"connect_nics": False, "network_map": {"VM Network": "VM Network", "Backup": "Backup"}}

        adapters = _restored_adapters(self.config(), parameters, in_place=True)

        self.assertEqual(adapters, ADAPTERS)

    def test_a_new_vm_with_false_has_every_adapter_disconnected_on_its_network(self) -> None:
        adapters = _restored_adapters(self.config(), {"connect_nics": False}, in_place=False)

        self.assertEqual([(a["network"], a["connected"]) for a in adapters], [("VM Network", False), ("Backup", False)])

    def test_a_new_vm_with_true_or_without_the_field_keeps_the_adapters_of_the_point(self) -> None:
        self.assertIsNone(_restored_adapters(self.config(), {"connect_nics": True}, in_place=False))
        self.assertIsNone(_restored_adapters(self.config(), {}, in_place=False))

    def test_a_mapping_still_moves_an_adapter_and_keeps_its_connection(self) -> None:
        adapters = _restored_adapters(
            self.config(), {"connect_nics": True, "network_adapter_map": [{"index": 0, "target_network": "Lab"}]}, in_place=False
        )

        self.assertEqual(adapters[0], {"label": "Network adapter 1", "network": "Lab", "connected": True, "source_network": "VM Network"})
        self.assertEqual(adapters[1], ADAPTERS[1])

    def test_a_mapping_with_false_moves_it_and_disconnects_both(self) -> None:
        adapters = _restored_adapters(
            self.config(), {"connect_nics": False, "network_map": {"Backup": "Lab"}}, in_place=False
        )

        self.assertEqual([(a["network"], a["connected"]) for a in adapters], [("VM Network", False), ("Lab", False)])


if __name__ == "__main__":
    unittest.main()
