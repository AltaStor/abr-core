# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import HYPERVISORS, RESOURCES_BY_HV
from python.srv.plugins import build_hypervisor_plugin
from python.srv.services import api_errors, inventory_management
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import inventory_admin, inventory_records
from python.srv.services.inventory_management import (
    HyperVAuthError,
    HyperVCertificateError,
    HyperVUnreachableError,
)

HYPERV_HOST = os.getenv("ABR_TEST_HYPERV_HOST", "192.0.2.10")
HYPERV_CLUSTER_HOST = os.getenv("ABR_TEST_HYPERV_CLUSTER_HOST", "192.0.2.11")
HYPERV_USERNAME = os.getenv("ABR_TEST_HYPERV_USERNAME", "EXAMPLE\\Administrator")
HYPERV_PASSWORD = os.getenv("ABR_TEST_HYPERV_PASSWORD", "test-password")
HYPERV_NODE_A = os.getenv("ABR_TEST_HYPERV_NODE_A", "node-a")
HYPERV_NODE_B = os.getenv("ABR_TEST_HYPERV_NODE_B", "node-b")
HYPERV_CLUSTER_NAME = os.getenv("ABR_TEST_HYPERV_CLUSTER_NAME", "node-cluster")
HYPERV_DNS_SUFFIX = os.getenv("ABR_TEST_HYPERV_DNS_SUFFIX", "example.test")
HYPERV_SECOND_HOST = os.getenv("ABR_TEST_HYPERV_SECOND_HOST", "192.0.2.12")
VCENTER_HOST = os.getenv("ABR_TEST_VCENTER_HOST", "192.0.2.20")
VCENTER_USERNAME = os.getenv("ABR_TEST_VCENTER_USERNAME", "administrator@vsphere.local")
VCENTER_PASSWORD = os.getenv("ABR_TEST_VCENTER_PASSWORD", "test-password")

CLUSTER_IDENTITY = {
    "computer": HYPERV_NODE_A.upper(),
    "cluster": HYPERV_CLUSTER_NAME,
    "version": "Microsoft Windows Server 2025 Datacenter",
}
OTHER_NODE_IDENTITY = {
    "computer": HYPERV_NODE_B.upper(),
    "cluster": HYPERV_CLUSTER_NAME,
    "version": "Microsoft Windows Server 2025 Datacenter",
}
STANDALONE_IDENTITY = {"computer": "node-solo", "cluster": "", "version": "Windows Server 2022"}

HYPERV_PAYLOAD = {
    "name": "HyperV-01",
    "type": "hyper-v",
    "address": HYPERV_HOST,
    "username": HYPERV_USERNAME,
    "password": HYPERV_PASSWORD,
    "insecure": True,
}

VSPHERE_PAYLOAD = {
    "name": "vCenter-01",
    "type": "vsphere",
    "address": VCENTER_HOST,
    "username": VCENTER_USERNAME,
    "password": VCENTER_PASSWORD,
    "insecure": True,
}


class InventoryStatusAfterRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def tearDown(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def test_a_hyperv_host_that_answered_is_registered_as_available(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider, "test_connection", return_value=None
        ):
            created = inventory_admin.create_inventory_record(dict(HYPERV_PAYLOAD))

        self.assertEqual(created["status"], "available")
        self.assertTrue(created["status_checked_at"])
        self.assertIsNone(created["status_error"])
        self.assertEqual(HYPERVISORS[created["id"]]["status"], "available")

    def test_a_vcenter_that_answered_is_registered_as_available_too(self) -> None:
        with patch.object(inventory_management, "_endpoint_reachable", return_value=True), patch.object(
            inventory_management.VsphereInventoryProvider, "test_connection", return_value=None
        ):
            created = inventory_admin.create_inventory_record(dict(VSPHERE_PAYLOAD))

        self.assertEqual(created["status"], "available")
        self.assertTrue(created["status_checked_at"])

    def test_a_type_the_server_cannot_prove_stays_unknown(self) -> None:
        payload = {"name": "mock-01", "type": "mock", "address": "10.0.0.5", "token": "t"}

        with patch.dict("os.environ", {"ABR_ENABLE_MOCK_INVENTORY": "1"}):
            created = inventory_admin.create_inventory_record(payload)

        self.assertEqual(created["status"], "unknown")
        self.assertIsNone(created["status_checked_at"])

    def test_xcp_ng_is_refused_as_a_type_the_product_does_not_support(self) -> None:
        payload = {"name": "xcp-01", "type": "xcp-ng", "address": "xcp-ng.invalid", "token": "t"}

        with self.assertRaises(api_errors.ApiError) as caught:
            inventory_admin.create_inventory_record(payload)

        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "invalid_inventory"))
        self.assertIn("Unsupported inventory type: xcp-ng", caught.exception.message)
        self.assertEqual(list(HYPERVISORS), [])

    def test_an_old_xcp_ng_inventory_is_refused_on_test_and_rescan(self) -> None:
        HYPERVISORS["xcp-01"] = {"id": "xcp-01", "name": "xcp-01", "type": "xcp-ng", "kind": "xcp-ng", "metadata": {}}

        for call in (inventory_admin.test_inventory, inventory_admin.rescan_inventory):
            with self.assertRaises(api_errors.ApiError) as caught:
                call("xcp-01")

            self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "invalid_inventory"))
            self.assertIn("Unsupported inventory type: xcp-ng", caught.exception.message)

    def test_a_refused_host_is_not_registered_at_all(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider,
            "test_connection",
            side_effect=HyperVAuthError(HYPERV_HOST, HYPERV_USERNAME, "401"),
        ):
            with self.assertRaises(api_errors.ApiError) as caught:
                inventory_admin.create_inventory_record(dict(HYPERV_PAYLOAD))

        self.assertEqual(caught.exception.details.get("reason"), "auth")
        self.assertEqual(list(HYPERVISORS), [])


class InventoryStatusAfterAnEditTests(unittest.TestCase):
    def setUp(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        with patch.object(
            inventory_management.HyperVInventoryProvider, "test_connection", return_value=None
        ):
            self.created = inventory_admin.create_inventory_record(dict(HYPERV_PAYLOAD))
        self.inventory_id = self.created["id"]

    def tearDown(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def test_an_edit_that_still_answers_stays_available(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider, "test_connection", return_value=None
        ) as check:
            edited = inventory_admin.edit_inventory_record(self.inventory_id, {"password": "new-secret"})

        check.assert_called_once()
        self.assertEqual(edited["status"], "available")
        self.assertIsNone(edited["status_error"])

    def test_an_edit_that_breaks_the_connection_is_saved_but_marked_unavailable(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider,
            "test_connection",
            side_effect=HyperVAuthError(HYPERV_HOST, HYPERV_USERNAME, "401"),
        ):
            edited = inventory_admin.edit_inventory_record(self.inventory_id, {"password": "wrong"})

        self.assertEqual(edited["status"], "unavailable")
        self.assertIn("rejected the credentials", edited["status_error"])
        self.assertTrue(edited["status_checked_at"])
        self.assertEqual(HYPERVISORS[self.inventory_id]["status"], "unavailable")
        self.assertEqual(
            HYPERVISORS[self.inventory_id]["metadata"]["credentials"]["password"], "wrong"
        )

    def test_an_edit_of_the_address_is_re_checked_as_well(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider,
            "test_connection",
            side_effect=HyperVUnreachableError(HYPERV_SECOND_HOST, [5986, 5985]),
        ):
            edited = inventory_admin.edit_inventory_record(self.inventory_id, {"address": HYPERV_SECOND_HOST})

        self.assertEqual(edited["status"], "unavailable")
        self.assertIn("did not answer WinRM", edited["status_error"])

    def test_renaming_an_inventory_does_not_touch_the_host(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider, "test_connection"
        ) as check:
            edited = inventory_admin.edit_inventory_record(self.inventory_id, {"name": "HyperV-01-renamed"})

        check.assert_not_called()
        self.assertEqual(edited["name"], "HyperV-01-renamed")
        self.assertEqual(edited["status"], "available")

    def test_editing_only_the_description_does_not_touch_the_host(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider, "test_connection"
        ) as check:
            inventory_admin.edit_inventory_record(self.inventory_id, {"description": "lab cluster"})

        check.assert_not_called()


class InventoryStatusFromAnExplicitTestTests(unittest.TestCase):
    def setUp(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        with patch.object(
            inventory_management.HyperVInventoryProvider, "test_connection", return_value=None
        ):
            self.inventory_id = inventory_admin.create_inventory_record(dict(HYPERV_PAYLOAD))["id"]

    def tearDown(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def test_a_failed_test_records_why_the_inventory_is_unavailable(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider,
            "test_connection",
            side_effect=HyperVUnreachableError(HYPERV_HOST, [5986, 5985]),
        ):
            result = inventory_admin.test_inventory(self.inventory_id)

        self.assertEqual(result["status"], "error")
        record = HYPERVISORS[self.inventory_id]
        self.assertEqual(record["status"], "unavailable")
        self.assertIn("did not answer WinRM", record["status_error"])
        self.assertTrue(record["status_checked_at"])

    def test_a_passing_test_clears_the_reason(self) -> None:
        with patch.object(
            inventory_management.HyperVInventoryProvider,
            "test_connection",
            side_effect=HyperVUnreachableError(HYPERV_HOST, [5986, 5985]),
        ):
            inventory_admin.test_inventory(self.inventory_id)
        with patch.object(
            inventory_management.HyperVInventoryProvider, "test_connection", return_value=None
        ):
            result = inventory_admin.test_inventory(self.inventory_id)

        self.assertEqual(result["status"], "success")
        record = HYPERVISORS[self.inventory_id]
        self.assertEqual(record["status"], "available")
        self.assertIsNone(record["status_error"])

    def test_the_inventory_dto_carries_the_status_and_when_it_was_checked(self) -> None:
        item = inventory_records.normalize_inventory_record(HYPERVISORS[self.inventory_id])

        self.assertIn("status_checked_at", item)
        self.assertIn("status_error", item)
        self.assertEqual(item["status"], "available")


class _Provider:
    def __init__(self, during=None, error: Exception | None = None) -> None:
        self.during = during
        self.error = error

    def rescan(self, record: dict) -> list[dict]:
        if self.during is not None:
            self.during()
        if self.error is not None:
            raise self.error
        return [{"resource_type": "virtual_machine", "external_id": "vm-1", "name": "web01", "payload": {}}]

    def test_connection(self, record: dict) -> dict:
        if self.during is not None:
            self.during()
        if self.error is not None:
            raise self.error
        return {}


class InventoryCheckRacingAnEditTests(unittest.TestCase):
    def setUp(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        with patch.object(
            inventory_management.HyperVInventoryProvider, "test_connection", return_value=None
        ):
            self.inventory_id = inventory_admin.create_inventory_record(dict(HYPERV_PAYLOAD))["id"]

    def tearDown(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def _edit(self, error: Exception | None = None):
        def edit() -> None:
            with patch.object(inventory_admin.InventoryProviderRegistry, "resolve", return_value=_Provider(error=error)):
                inventory_admin.edit_inventory_record(self.inventory_id, {"password": "changed"})

        return edit

    def _run(self, action, provider: _Provider):
        with patch.object(inventory_admin.InventoryProviderRegistry, "resolve", return_value=provider):
            return action(self.inventory_id)

    def test_a_rescan_that_ends_after_a_wrong_password_was_saved_keeps_the_edit_unavailable(self) -> None:
        wrong = self._edit(HyperVAuthError(HYPERV_HOST, HYPERV_USERNAME, "401"))

        with self.assertRaises(ApiError) as caught:
            self._run(inventory_admin.rescan_inventory, _Provider(during=wrong))

        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "inventory_changed_during_rescan"))
        self.assertIn("keeps the status the newer check gave it (unavailable). Rescan it again.", caught.exception.message)
        record = HYPERVISORS[self.inventory_id]
        self.assertEqual(record["status"], "unavailable")
        self.assertIn("rejected the credentials", record["status_error"])
        self.assertIsNone(record.get("last_scan_at"))
        self.assertEqual(RESOURCES_BY_HV.get(self.inventory_id) or {}, {})

    def test_a_rescan_that_fails_after_a_working_password_was_saved_keeps_the_edit_available(self) -> None:
        HYPERVISORS[self.inventory_id] = {**HYPERVISORS[self.inventory_id], "status": "unavailable", "status_error": "old"}
        right = self._edit()

        with self.assertRaises(ApiError) as caught:
            self._run(inventory_admin.rescan_inventory, _Provider(during=right, error=HyperVAuthError(HYPERV_HOST, HYPERV_USERNAME, "401")))

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(HYPERVISORS[self.inventory_id]["status"], "available")
        self.assertIsNone(HYPERVISORS[self.inventory_id]["status_error"])

    def test_a_test_that_answers_after_an_edit_does_not_overwrite_it(self) -> None:
        wrong = self._edit(HyperVAuthError(HYPERV_HOST, HYPERV_USERNAME, "401"))

        self._run(inventory_admin.test_inventory, _Provider(during=wrong))

        self.assertEqual(HYPERVISORS[self.inventory_id]["status"], "unavailable")

    def test_what_the_rescan_itself_records_does_not_count_as_an_edit(self) -> None:
        def learn() -> None:
            metadata = dict(HYPERVISORS[self.inventory_id]["metadata"])
            inventory_admin.update_hypervisor_fields(self.inventory_id, {"metadata": {**metadata, "protocol": "https"}})

        result = self._run(inventory_admin.rescan_inventory, _Provider(during=learn))

        self.assertEqual(result["status"], "available")
        self.assertTrue(HYPERVISORS[self.inventory_id]["last_scan_at"])
        self.assertEqual(result["discovery"]["vm_count"], 1)

    def test_renaming_the_inventory_during_a_rescan_keeps_the_rescan(self) -> None:
        def rename() -> None:
            inventory_admin.edit_inventory_record(self.inventory_id, {"name": "HyperV-01-renamed"})

        result = self._run(inventory_admin.rescan_inventory, _Provider(during=rename))

        self.assertEqual(result["status"], "available")
        self.assertEqual(HYPERVISORS[self.inventory_id]["name"], "HyperV-01-renamed")

    def test_the_first_scan_after_add_keeps_a_wrong_password_saved_meanwhile(self) -> None:
        wrong = self._edit(HyperVAuthError(HYPERV_HOST, HYPERV_USERNAME, "401"))

        with patch.object(inventory_admin.InventoryProviderRegistry, "resolve", return_value=_Provider(during=wrong)), self.assertLogs(
            inventory_admin.LOGGER, "WARNING"
        ) as logged:
            inventory_admin.schedule_inventory_discovery(self.inventory_id).join()

        self.assertEqual(HYPERVISORS[self.inventory_id]["status"], "unavailable")
        self.assertIn("were changed while it was rescanned", "".join(logged.output))

    def test_an_edit_that_saves_the_same_password_leaves_a_running_rescan_alone(self) -> None:
        def same() -> None:
            with patch.object(inventory_admin.InventoryProviderRegistry, "resolve", return_value=_Provider()):
                inventory_admin.edit_inventory_record(self.inventory_id, {"password": HYPERV_PASSWORD})

        result = self._run(inventory_admin.rescan_inventory, _Provider(during=same))

        self.assertEqual(result["status"], "available")
        self.assertNotIn("connection_revision", HYPERVISORS[self.inventory_id])

    def test_an_inventory_removed_during_its_rescan_answers_not_found(self) -> None:
        def remove() -> None:
            HYPERVISORS.pop(self.inventory_id)

        with self.assertRaises(ApiError) as caught:
            self._run(inventory_admin.rescan_inventory, _Provider(during=remove))

        self.assertEqual(caught.exception.status_code, 404)

    def test_metadata_read_before_an_edit_is_not_written_back(self) -> None:
        stale = dict(HYPERVISORS[self.inventory_id])
        self._edit()()

        written = inventory_admin.update_hypervisor_unless_reconnected(stale, {"metadata": stale["metadata"]})

        self.assertFalse(written)
        self.assertEqual(HYPERVISORS[self.inventory_id]["metadata"]["credentials"]["password"], "changed")

    def test_the_revision_is_not_shown(self) -> None:
        self._edit()()

        self.assertIn("connection_revision", HYPERVISORS[self.inventory_id])
        self.assertNotIn("connection_revision", inventory_records.normalize_inventory_record(HYPERVISORS[self.inventory_id]))


if __name__ == "__main__":
    unittest.main()


def _add_hyperv(name: str, address: str, identity: dict) -> dict:
    payload = dict(HYPERV_PAYLOAD)
    payload["name"] = name
    payload["address"] = address
    with patch.object(
        inventory_management.HyperVInventoryProvider, "test_connection", return_value=identity
    ):
        return inventory_admin.create_inventory_record(payload)


class OneClusterIsRegisteredOnceTests(unittest.TestCase):
    def setUp(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def tearDown(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def test_the_cluster_a_host_belongs_to_is_remembered_on_the_record(self) -> None:
        created = _add_hyperv("node-01", HYPERV_HOST, CLUSTER_IDENTITY)

        metadata = HYPERVISORS[created["id"]]["metadata"]
        self.assertEqual(metadata["cluster_name"], HYPERV_CLUSTER_NAME)
        self.assertEqual(metadata["computer_name"], HYPERV_NODE_A.upper())

    def test_the_same_cluster_under_its_cluster_address_is_refused(self) -> None:
        _add_hyperv("node-01", HYPERV_HOST, CLUSTER_IDENTITY)

        with self.assertRaises(api_errors.ApiError) as caught:
            _add_hyperv("cluster", HYPERV_CLUSTER_HOST, OTHER_NODE_IDENTITY)

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.code, "inventory_already_registered")
        self.assertEqual(caught.exception.details.get("scope"), "cluster")
        self.assertEqual(caught.exception.details.get("existing_name"), "node-01")
        self.assertEqual(len(HYPERVISORS), 1)

    def test_another_cluster_is_still_accepted(self) -> None:
        _add_hyperv("node-01", HYPERV_HOST, CLUSTER_IDENTITY)

        _add_hyperv("other", "10.0.0.5", {"computer": "HV-9", "cluster": "other-cluster"})

        self.assertEqual(len(HYPERVISORS), 2)

    def test_the_same_standalone_host_twice_is_refused_by_its_computer_name(self) -> None:
        _add_hyperv("solo", "10.0.0.7", STANDALONE_IDENTITY)

        with self.assertRaises(api_errors.ApiError) as caught:
            _add_hyperv("solo-again", "10.0.0.8", STANDALONE_IDENTITY)

        self.assertEqual(caught.exception.details.get("scope"), "host")
        self.assertEqual(len(HYPERVISORS), 1)

    def test_a_standalone_host_does_not_collide_with_a_cluster_member(self) -> None:
        _add_hyperv("node-01", HYPERV_HOST, CLUSTER_IDENTITY)

        _add_hyperv("solo", "10.0.0.7", {"computer": HYPERV_NODE_A.upper(), "cluster": ""})

        self.assertEqual(len(HYPERVISORS), 2)

    def test_a_record_registered_before_this_check_does_not_block_anything(self) -> None:
        legacy = _add_hyperv("legacy", HYPERV_HOST, {})
        self.assertNotIn("cluster_name", HYPERVISORS[legacy["id"]]["metadata"])

        _add_hyperv("cluster", HYPERV_CLUSTER_HOST, CLUSTER_IDENTITY)

        self.assertEqual(len(HYPERVISORS), 2)

    def test_an_edit_that_points_at_an_already_registered_cluster_is_refused(self) -> None:
        _add_hyperv("node-01", HYPERV_HOST, CLUSTER_IDENTITY)
        other = _add_hyperv("other", "10.0.0.5", {"computer": "HV-9", "cluster": "other-cluster"})

        with patch.object(
            inventory_management.HyperVInventoryProvider,
            "test_connection",
            return_value=OTHER_NODE_IDENTITY,
        ):
            with self.assertRaises(api_errors.ApiError) as caught:
                inventory_admin.edit_inventory_record(other["id"], {"address": HYPERV_CLUSTER_HOST})

        self.assertEqual(caught.exception.code, "inventory_already_registered")
        self.assertEqual(HYPERVISORS[other["id"]]["metadata"]["cluster_name"], "other-cluster")

    def test_re_checking_the_same_inventory_does_not_collide_with_itself(self) -> None:
        created = _add_hyperv("node-01", HYPERV_HOST, CLUSTER_IDENTITY)

        with patch.object(
            inventory_management.HyperVInventoryProvider,
            "test_connection",
            return_value=OTHER_NODE_IDENTITY,
        ):
            edited = inventory_admin.edit_inventory_record(created["id"], {"address": HYPERV_CLUSTER_HOST})

        self.assertEqual(edited["status"], "available")
        self.assertEqual(HYPERVISORS[created["id"]]["metadata"]["computer_name"], HYPERV_NODE_B.upper())


class HyperVPluginPortTests(unittest.TestCase):
    @staticmethod
    def _record(**metadata) -> dict:
        return {
            "id": "hv-1",
            "kind": "hyper-v",
            "metadata": {
                "host": HYPERV_HOST,
                "credentials": {"username": "u", "password": "p"},
                **metadata,
            },
        }

    def test_a_port_nobody_asked_for_leaves_both_winrm_ports_open_to_try(self) -> None:
        node = build_hypervisor_plugin(self._record(port=5986, port_explicit=False))

        self.assertIsNone(node.port)
        self.assertEqual(node._candidate_ports(), [5986, 5985])

    def test_a_port_the_operator_set_is_the_only_one_tried(self) -> None:
        node = build_hypervisor_plugin(self._record(port=5985, port_explicit=True))

        self.assertEqual(node.port, 5985)
        self.assertEqual(node._candidate_ports(), [5985])


class InventoryEditTlsTests(unittest.TestCase):
    def setUp(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        self.addCleanup(HYPERVISORS.clear)
        self.addCleanup(RESOURCES_BY_HV.clear)
        reachable = patch.object(inventory_management, "_endpoint_reachable", return_value=True)
        reachable.start()
        self.addCleanup(reachable.stop)

    def _vcenter(self, *, insecure: bool = True) -> dict:
        with patch.object(inventory_management.VsphereInventoryProvider, "test_connection", return_value=None):
            return inventory_admin.create_inventory_record({**VSPHERE_PAYLOAD, "insecure": insecure})

    def _untrusted(self):
        return patch.object(
            inventory_management.VsphereInventoryProvider,
            "test_connection",
            side_effect=OSError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate"),
        )

    def test_turning_verification_on_for_an_untrusted_certificate_is_refused_and_nothing_changes(self) -> None:
        created = self._vcenter()
        before = dict(HYPERVISORS[created["id"]])

        with self._untrusted(), self.assertRaises(ApiError) as caught:
            inventory_admin.edit_inventory_record(created["id"], {"insecure": False})

        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "inventory_unreachable"))
        self.assertEqual(caught.exception.details["reason"], "certificate")
        self.assertIn("is not trusted by this backup server", caught.exception.message)
        self.assertIn("is left as it was", caught.exception.message)
        self.assertNotIn("register", caught.exception.message)
        self.assertEqual(HYPERVISORS[created["id"]], before)
        self.assertFalse(HYPERVISORS[created["id"]]["metadata"]["verify_ssl"])

    def test_turning_verification_on_for_a_trusted_certificate_is_saved(self) -> None:
        created = self._vcenter()

        with patch.object(inventory_management.VsphereInventoryProvider, "test_connection", return_value=None):
            edited = inventory_admin.edit_inventory_record(created["id"], {"insecure": False})

        self.assertEqual(edited["status"], "available")
        self.assertTrue(HYPERVISORS[created["id"]]["metadata"]["verify_ssl"])

    def test_a_new_address_of_a_verifying_inventory_with_an_untrusted_certificate_is_refused(self) -> None:
        created = self._vcenter(insecure=False)

        with self._untrusted(), self.assertRaises(ApiError) as caught:
            inventory_admin.edit_inventory_record(created["id"], {"address": "192.0.2.21"})

        self.assertEqual(caught.exception.details["reason"], "certificate")
        self.assertEqual(HYPERVISORS[created["id"]]["metadata"]["host"], VCENTER_HOST)

    def test_another_change_that_fails_on_the_certificate_is_saved_and_shown_unavailable_as_before(self) -> None:
        created = self._vcenter(insecure=False)

        with self._untrusted():
            edited = inventory_admin.edit_inventory_record(created["id"], {"password": "new-test-password"})

        self.assertEqual(edited["status"], "unavailable")
        self.assertIn("certificate", HYPERVISORS[created["id"]]["status_error"])

    def test_turning_verification_off_is_saved_without_the_refusal(self) -> None:
        created = self._vcenter(insecure=False)

        with patch.object(inventory_management.VsphereInventoryProvider, "test_connection", return_value=None):
            edited = inventory_admin.edit_inventory_record(created["id"], {"insecure": True})

        self.assertEqual(edited["status"], "available")
        self.assertFalse(HYPERVISORS[created["id"]]["metadata"]["verify_ssl"])

    def test_a_hyperv_host_whose_certificate_is_not_trusted_keeps_its_setting_with_its_own_reason(self) -> None:
        with patch.object(inventory_management.HyperVInventoryProvider, "test_connection", return_value=None):
            created = inventory_admin.create_inventory_record(dict(HYPERV_PAYLOAD))
        refused = HyperVCertificateError(HYPERV_HOST, 5986, "self-signed certificate")

        with patch.object(inventory_management.HyperVInventoryProvider, "test_connection", side_effect=refused), self.assertRaises(ApiError) as caught:
            inventory_admin.edit_inventory_record(created["id"], {"insecure": False})

        self.assertIn(f"The TLS certificate of Hyper-V host {HYPERV_HOST}:5986 was not trusted", caught.exception.message)
        self.assertIn("is left as it was", caught.exception.message)
        self.assertFalse(HYPERVISORS[created["id"]]["metadata"]["verify_ssl"])
