# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import HYPERVISORS, RESOURCES_BY_HV
from python.srv.plugins.vcenter import host_cluster
from python.srv.plugins.vcenter.host_cluster import EsxHostInClusterError
from python.srv.services import inventory_management
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import inventory_admin
from python.srv.services.engine import inventory_admin as engine_inventory_admin
from python.srv.services.inventory_management import (
    InventoryUnreachableError,
    assert_inventory_registrable,
)

PAYLOAD = {
    "name": "probe-fake",
    "type": "vsphere",
    "address": "203.0.113.77",
    "username": "nobody@vsphere.local",
    "password": "definitely-not-real",
    "insecure": True,
}


def _record(host: str = "203.0.113.77") -> dict:
    return {
        "id": "inv-1",
        "name": "probe",
        "type": "vsphere",
        "kind": "vcenter",
        "metadata": {
            "host": host,
            "port": 443,
            "verify_ssl": False,
            "credentials": {"username": "u", "password": "p"},
        },
    }


class RegistrationRefusesAnEndpointItCannotUseTests(unittest.TestCase):
    def setUp(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def tearDown(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()

    def test_an_unreachable_address_is_refused_and_nothing_is_registered(self) -> None:
        with patch.object(inventory_management, "_endpoint_reachable", return_value=False):
            with self.assertRaises(ApiError) as caught:
                engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(caught.exception.code, "inventory_unreachable")
        self.assertIn("not reachable", caught.exception.message)
        self.assertEqual(caught.exception.details.get("reason"), "unreachable")
        self.assertEqual(list(HYPERVISORS), [])

    def test_rejected_credentials_are_named_as_such(self) -> None:
        failure = RuntimeError("Unable to connect")
        failure.__cause__ = Exception("vim.fault.InvalidLogin: Cannot complete login")

        with patch.object(inventory_management, "_endpoint_reachable", return_value=True), patch.object(
            inventory_management.VsphereInventoryProvider, "test_connection", side_effect=failure
        ):
            with self.assertRaises(ApiError) as caught:
                engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertEqual(caught.exception.details.get("reason"), "authentication")
        self.assertIn("rejected these credentials", caught.exception.message)
        self.assertEqual(list(HYPERVISORS), [])

    def test_a_refused_certificate_points_at_the_flag_when_verification_was_on(self) -> None:
        failure = RuntimeError("Unable to connect")
        failure.__cause__ = Exception("certificate verify failed: self signed certificate")
        payload = dict(PAYLOAD)
        payload.pop("insecure")

        with patch.object(inventory_management, "_endpoint_reachable", return_value=True), patch.object(
            inventory_management.VsphereInventoryProvider, "test_connection", side_effect=failure
        ):
            with self.assertRaises(ApiError) as caught:
                engine_inventory_admin.create_inventory_record(payload)

        self.assertEqual(caught.exception.details.get("reason"), "certificate")
        self.assertIn("--insecure", caught.exception.message)

    def test_a_tls_failure_with_insecure_already_set_does_not_suggest_it_again(self) -> None:
        failure = RuntimeError("Unable to connect")
        failure.__cause__ = Exception("ssl: wrong version number")

        with patch.object(inventory_management, "_endpoint_reachable", return_value=True), patch.object(
            inventory_management.VsphereInventoryProvider, "test_connection", side_effect=failure
        ):
            with self.assertRaises(ApiError) as caught:
                engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertEqual(caught.exception.details.get("reason"), "certificate")
        self.assertNotIn("--insecure", caught.exception.message)
        self.assertIn("Check the address and port", caught.exception.message)

    def test_any_other_connection_failure_still_refuses_with_its_detail(self) -> None:
        with patch.object(inventory_management, "_endpoint_reachable", return_value=True), patch.object(
            inventory_management.VsphereInventoryProvider,
            "test_connection",
            side_effect=RuntimeError("the server closed the connection"),
        ):
            with self.assertRaises(ApiError) as caught:
                engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertEqual(caught.exception.details.get("reason"), "connection")
        self.assertIn("closed the connection", caught.exception.message)
        self.assertEqual(list(HYPERVISORS), [])

    def test_a_reachable_endpoint_is_registered_as_before(self) -> None:
        with patch.object(inventory_admin, "assert_inventory_registrable", return_value=None):
            created = engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertEqual(created["name"], "probe-fake")
        self.assertIn(created["id"], HYPERVISORS)

    def test_a_clustered_esx_host_is_still_refused_with_its_own_code(self) -> None:
        with patch.object(inventory_management, "_endpoint_reachable", return_value=True), patch.object(
            inventory_management.VsphereInventoryProvider,
            "test_connection",
            side_effect=EsxHostInClusterError("cluster-1"),
        ):
            with self.assertRaises(ApiError) as caught:
                engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertEqual(caught.exception.code, "esx_host_in_cluster")
        self.assertEqual(list(HYPERVISORS), [])


class _Endpoint:
    def __init__(
        self,
        service_type: str,
        cluster: str | None = None,
        *,
        management_server: str = "",
        uuid: str = "4c4c4544-host",
        clusters_by_uuid: dict[str, str] | None = None,
        refuses: Exception | None = None,
        lists_host: bool = True,
    ) -> None:
        self.service_type = service_type
        self.cluster = cluster
        self.management_server = management_server
        self.uuid = uuid
        self.clusters_by_uuid = clusters_by_uuid or {}
        self.refuses = refuses
        self.lists_host = lists_host
        self.asked: list[tuple[str, str]] = []

    def node(self, *args, **kwargs):
        endpoint = self

        class _Node:
            def __enter__(self):
                if endpoint.refuses is not None:
                    raise endpoint.refuses
                return self

            def __exit__(self, *exc):
                return False

            def get_service_type(self):
                return endpoint.service_type

            def clustered_host_name(self):
                return endpoint.cluster

            def managed_host(self):
                return {"management_server": endpoint.management_server, "uuid": endpoint.uuid}

            def cluster_of_host(self, uuid, address):
                endpoint.asked.append((uuid, address))
                if not endpoint.lists_host:
                    raise LookupError(f"it does not list ESXi host {address} to the account registered for it")
                return endpoint.clusters_by_uuid.get(uuid)

        return _Node()


VCENTER_ADDRESS = "192.0.2.10"


def _vcenter_record() -> dict:
    return {
        "id": "vc-1",
        "name": "managing-vcenter",
        "type": "vsphere",
        "kind": "vcenter",
        "metadata": {
            "host": VCENTER_ADDRESS,
            "port": 443,
            "verify_ssl": False,
            "credentials": {"username": "administrator@vsphere.local", "password": "placeholder"},
        },
    }


class DirectEsxiRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        self.addCleanup(HYPERVISORS.clear)
        self.addCleanup(RESOURCES_BY_HV.clear)
        for patcher in (
            patch.object(inventory_management, "_endpoint_reachable", return_value=True),
            patch.object(inventory_admin, "AUTO_DISCOVER_ON_INVENTORY_ADD", False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.vcenter_probe = patch.object(host_cluster.socket, "create_connection").start()
        self.addCleanup(patch.stopall)

    def _connect_to(self, endpoint: _Endpoint, vcenter: _Endpoint | None = None):
        def connect(host, *args, **kwargs):
            if vcenter is not None and host == VCENTER_ADDRESS:
                return vcenter.node(host, *args, **kwargs)
            return endpoint.node(host, *args, **kwargs)

        module = types.SimpleNamespace(VCenterNode=connect)
        return patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": module})

    def _refused(self, endpoint: _Endpoint, vcenter: _Endpoint | None = None) -> ApiError:
        with self._connect_to(endpoint, vcenter), self.assertRaises(ApiError) as caught:
            engine_inventory_admin.create_inventory_record(dict(PAYLOAD))
        return caught.exception

    def test_a_standalone_esxi_host_is_registered(self) -> None:
        with self._connect_to(_Endpoint("HostAgent")):
            created = engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertIn(created["id"], HYPERVISORS)

    def test_an_esxi_host_in_a_cluster_keeps_its_own_code(self) -> None:
        with self._connect_to(_Endpoint("HostAgent", cluster="cluster-1")):
            with self.assertRaises(ApiError) as caught:
                engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertEqual(caught.exception.code, "esx_host_in_cluster")
        self.assertEqual(list(HYPERVISORS), [])

    def test_a_vcenter_is_registered_as_before(self) -> None:
        with self._connect_to(_Endpoint("VirtualCenter")):
            created = engine_inventory_admin.create_inventory_record(dict(PAYLOAD))

        self.assertIn(created["id"], HYPERVISORS)

    def test_editing_an_esxi_inventory_registered_earlier_keeps_it_available(self) -> None:
        HYPERVISORS["inv-1"] = _record()
        with self._connect_to(_Endpoint("HostAgent")), self.assertNoLogs("python.srv.services.engine", level="WARNING"):
            edited = engine_inventory_admin.edit_inventory_record("inv-1", {"password": "new-secret"})

        self.assertEqual(edited["status"], "available")
        self.assertIsNone(edited["status_error"])

    def test_an_esxi_inventory_tests_as_connected(self) -> None:
        HYPERVISORS["inv-1"] = _record()
        with self._connect_to(_Endpoint("HostAgent")):
            result = engine_inventory_admin.test_inventory("inv-1")

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["message"], "Connection successful")


    def test_a_host_in_a_cluster_of_a_registered_vcenter_is_refused_naming_the_cluster(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        vcenter = _Endpoint("VirtualCenter", clusters_by_uuid={"4c4c4544-host": "cluster-a"})

        refused = self._refused(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), vcenter)

        self.assertEqual((refused.status_code, refused.code), (409, "esx_host_in_cluster"))
        self.assertEqual(
            refused.details,
            {"cluster": "cluster-a", "management_server": VCENTER_ADDRESS, "vcenter_inventory": "managing-vcenter"},
        )
        self.assertIn(f"belongs to cluster 'cluster-a' of vCenter {VCENTER_ADDRESS}", refused.message)
        self.assertIn("through inventory 'managing-vcenter'", refused.message)
        self.assertEqual(vcenter.asked, [("4c4c4544-host", PAYLOAD["address"])])
        self.assertEqual(list(HYPERVISORS), ["vc-1"])

    def test_a_host_a_registered_vcenter_keeps_outside_any_cluster_is_refused_naming_that_vcenter(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        vcenter = _Endpoint("VirtualCenter")

        refused = self._refused(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), vcenter)

        self.assertEqual((refused.status_code, refused.code), (409, "esx_host_managed_by_vcenter"))
        self.assertEqual(refused.details, {"management_server": VCENTER_ADDRESS, "vcenter_inventory": "managing-vcenter"})
        self.assertEqual(
            refused.message,
            f"This ESXi host is managed by vCenter {VCENTER_ADDRESS}; hosts managed by a vCenter are reached only "
            "through it, so back up and restore its VMs through inventory 'managing-vcenter'. If that vCenter is down, "
            "inventory add --bypass-vcenter (bypass_vcenter in the API) registers the host directly; that inventory "
            "stays until it is removed.",
        )
        self.assertEqual(list(HYPERVISORS), ["vc-1"])

    def test_a_host_managed_by_a_vcenter_this_server_does_not_know_is_refused(self) -> None:
        refused = self._refused(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS))

        self.assertEqual((refused.status_code, refused.code), (409, "esx_host_managed_by_vcenter"))
        self.assertEqual(refused.details, {"management_server": VCENTER_ADDRESS})
        self.assertIn(f"managed by vCenter {VCENTER_ADDRESS}; hosts managed by a vCenter are reached only", refused.message)
        self.assertIn(f"register vCenter {VCENTER_ADDRESS} instead", refused.message)
        self.assertNotIn("cluster", refused.message)
        self.assertEqual(list(HYPERVISORS), [])

    def test_a_host_whose_registered_vcenter_cannot_be_asked_is_refused_with_the_reason(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        login_refused = RuntimeError("login refused")
        login_refused.msg = "Cannot complete login due to an incorrect user name or password."
        vcenter = _Endpoint("VirtualCenter", refuses=login_refused)

        refused = self._refused(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), vcenter)

        self.assertEqual((refused.status_code, refused.code), (409, "esx_host_managed_by_vcenter"))
        self.assertEqual(refused.details, {"management_server": VCENTER_ADDRESS, "vcenter_inventory": "managing-vcenter"})
        self.assertIn(
            "Inventory 'managing-vcenter' could not be asked about this host just now: Cannot complete login due to an "
            "incorrect user name or password.",
            refused.message,
        )
        self.assertEqual(list(HYPERVISORS), ["vc-1"])

    def test_the_managing_vcenter_is_found_by_the_address_its_name_resolves_to(self) -> None:
        record = _vcenter_record()
        record["metadata"]["host"] = "vcenter.example.test"
        HYPERVISORS["vc-1"] = record

        def resolve(name, *args, **kwargs):
            if name == "vcenter.example.test":
                return [(2, 1, 6, "", (VCENTER_ADDRESS, 0))]
            raise OSError("unknown name")

        with patch.object(host_cluster.socket, "getaddrinfo", side_effect=resolve):
            found = host_cluster.registered_vcenter(VCENTER_ADDRESS, "inv-1", HYPERVISORS.values())

        self.assertEqual(found["id"], "vc-1")

    def test_the_host_itself_is_never_taken_for_its_managing_vcenter(self) -> None:
        HYPERVISORS["inv-1"] = _record(host=VCENTER_ADDRESS)

        self.assertIsNone(host_cluster.registered_vcenter(VCENTER_ADDRESS, "inv-1", HYPERVISORS.values()))

    def test_inventory_test_of_a_clustered_host_registered_earlier_names_the_cluster(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        HYPERVISORS["inv-1"] = _record()
        vcenter = _Endpoint("VirtualCenter", clusters_by_uuid={"4c4c4544-host": "cluster-a"})

        with self._connect_to(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), vcenter):
            result = engine_inventory_admin.test_inventory("inv-1")

        self.assertEqual((result["status"], result["code"], result["cluster"]), ("error", "esx_host_in_cluster", "cluster-a"))
        self.assertEqual(HYPERVISORS["inv-1"]["status"], "unavailable")

    def test_inventory_test_of_a_host_of_an_unknown_vcenter_says_why_and_keeps_the_inventory_as_it_was(self) -> None:
        HYPERVISORS["inv-1"] = {**_record(), "status": "available"}

        with self._connect_to(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS)):
            result = engine_inventory_admin.test_inventory("inv-1")

        self.assertEqual((result["status"], result["code"]), ("error", "esx_host_managed_by_vcenter"))
        self.assertEqual(result["management_server"], VCENTER_ADDRESS)
        self.assertEqual(HYPERVISORS["inv-1"]["status"], "available")

    def test_editing_a_clustered_host_registered_earlier_marks_it_unavailable(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        HYPERVISORS["inv-1"] = _record()
        vcenter = _Endpoint("VirtualCenter", clusters_by_uuid={"4c4c4544-host": "cluster-a"})

        with self._connect_to(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), vcenter):
            edited = engine_inventory_admin.edit_inventory_record("inv-1", {"password": "new-secret"})

        self.assertEqual(edited["status"], "unavailable")
        self.assertIn("belongs to cluster 'cluster-a'", edited["status_error"])

    def test_a_host_of_a_registered_vcenter_that_cannot_be_reached_is_refused_without_a_login(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        vcenter = _Endpoint("VirtualCenter", refuses=AssertionError("logged in to an unreachable vCenter"))
        self.vcenter_probe.side_effect = TimeoutError("timed out")

        refused = self._refused(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), vcenter)

        self.assertEqual((refused.status_code, refused.code), (409, "esx_host_managed_by_vcenter"))
        self.assertIn(f"managed by vCenter {VCENTER_ADDRESS}", refused.message)
        self.assertIn(f"{VCENTER_ADDRESS}:443 is not reachable from the backup server", refused.message)
        self.assertEqual(self.vcenter_probe.call_args.kwargs["timeout"], inventory_management.inventory_connect_timeout())
        self.assertEqual(list(HYPERVISORS), ["vc-1"])

    def test_a_host_the_registered_vcenter_does_not_list_is_refused(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        vcenter = _Endpoint("VirtualCenter", lists_host=False)

        refused = self._refused(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), vcenter)

        self.assertEqual((refused.status_code, refused.code), (409, "esx_host_managed_by_vcenter"))
        self.assertIn(f"it does not list ESXi host {PAYLOAD['address']}", refused.message)
        self.assertEqual(list(HYPERVISORS), ["vc-1"])

    def test_editing_a_host_of_an_unknown_vcenter_keeps_it_available_and_logs_why(self) -> None:
        HYPERVISORS["inv-1"] = {**_record(), "status": "unavailable", "status_error": "wrong password"}

        with self._connect_to(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS)), self.assertLogs(
            "python.srv.services.engine", level="WARNING"
        ) as logs:
            edited = engine_inventory_admin.edit_inventory_record("inv-1", {"password": "new-secret"})

        self.assertEqual(edited["status"], "available")
        self.assertIsNone(edited["status_error"])
        self.assertTrue(any(f"managed by vCenter {VCENTER_ADDRESS}; hosts managed" in line for line in logs.output))

    def test_inventory_test_of_a_host_its_registered_vcenter_keeps_outside_a_cluster_answers_as_add_and_keeps_it(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        HYPERVISORS["inv-1"] = {**_record(), "status": "available"}

        with self._connect_to(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), _Endpoint("VirtualCenter")):
            result = engine_inventory_admin.test_inventory("inv-1")

        self.assertEqual((result["status"], result["code"]), ("error", "esx_host_managed_by_vcenter"))
        self.assertEqual(result["vcenter_inventory"], "managing-vcenter")
        self.assertEqual(HYPERVISORS["inv-1"]["status"], "available")

    def test_bypass_vcenter_registers_a_managed_host_with_a_warning(self) -> None:
        self.vcenter_probe.side_effect = TimeoutError("timed out")
        HYPERVISORS["vc-1"] = _vcenter_record()

        with self._connect_to(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), _Endpoint("VirtualCenter")):
            created = engine_inventory_admin.create_inventory_record({**PAYLOAD, "bypass_vcenter": True})

        self.assertEqual(created["status"], "available")
        self.assertEqual(
            created["warnings"],
            [
                (
                    f"This ESXi host is managed by vCenter {VCENTER_ADDRESS} and is reached directly only because "
                    f"--bypass-vcenter was given; remove this inventory once vCenter {VCENTER_ADDRESS} is back: until "
                    "then its VMs are listed twice, and a backup through it is refused while that vCenter answers and "
                    "keeps the host in a cluster."
                )
            ],
        )
        metadata = HYPERVISORS[created["id"]]["metadata"]
        self.assertEqual((metadata["bypass_vcenter"], metadata["managed_by_vcenter"]), (True, VCENTER_ADDRESS))
        self.assertFalse(self.vcenter_probe.called)

    def test_bypass_vcenter_also_takes_a_clustered_host(self) -> None:
        HYPERVISORS["vc-1"] = _vcenter_record()
        vcenter = _Endpoint("VirtualCenter", clusters_by_uuid={"4c4c4544-host": "cluster-a"})

        with self._connect_to(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS), vcenter):
            created = engine_inventory_admin.create_inventory_record({**PAYLOAD, "bypass_vcenter": True})

        self.assertIn(created["id"], HYPERVISORS)
        self.assertEqual(vcenter.asked, [])

    def test_a_bypassed_inventory_tests_as_connected_with_the_warning(self) -> None:
        HYPERVISORS["inv-1"] = _record()
        HYPERVISORS["inv-1"]["metadata"]["bypass_vcenter"] = True

        with self._connect_to(_Endpoint("HostAgent", management_server=VCENTER_ADDRESS)):
            result = engine_inventory_admin.test_inventory("inv-1")

        self.assertEqual((result["status"], result["message"]), ("success", "Connection successful"))
        self.assertIn(f"managed by vCenter {VCENTER_ADDRESS}", result["warnings"][0])
        self.assertNotIn("cluster_name", HYPERVISORS["inv-1"]["metadata"])

    def test_bypass_vcenter_on_a_standalone_host_is_dropped_without_a_word(self) -> None:
        with self._connect_to(_Endpoint("HostAgent")):
            created = engine_inventory_admin.create_inventory_record({**PAYLOAD, "bypass_vcenter": True})

        self.assertNotIn("warnings", created)
        self.assertNotIn("bypass_vcenter", HYPERVISORS[created["id"]]["metadata"])

    def test_bypass_vcenter_is_refused_for_another_platform(self) -> None:
        with self.assertRaises(ApiError) as caught:
            engine_inventory_admin.create_inventory_record(
                {"name": "hv", "type": "hyper-v", "address": "192.0.2.30", "username": "u", "password": "p", "bypass_vcenter": True}
            )

        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "invalid_inventory"))
        self.assertIn("--bypass-vcenter", caught.exception.message)


class RegistrationCheckShapeTests(unittest.TestCase):
    def test_a_non_vsphere_inventory_is_not_probed(self) -> None:
        record = _record()
        record["type"] = "mock"
        record["kind"] = "mock"

        with patch.object(inventory_management, "_endpoint_reachable", return_value=True) as probe:
            assert_inventory_registrable(record)

        probe.assert_not_called()

    def test_the_probe_is_bounded_by_the_configured_timeout(self) -> None:
        with patch.object(inventory_management, "_endpoint_reachable", return_value=False) as probe:
            with self.assertRaises(InventoryUnreachableError):
                assert_inventory_registrable(_record())

        self.assertEqual(
            probe.call_args.kwargs["timeout"],
            float(inventory_management.inventory_connect_timeout()),
        )

    def test_the_check_authenticates_rather_than_walking_the_inventory(self) -> None:
        with patch.object(inventory_management, "_endpoint_reachable", return_value=True), patch.object(
            inventory_management.VsphereInventoryProvider, "test_connection", return_value=None
        ) as connect, patch.object(
            inventory_management.VsphereInventoryProvider, "rescan"
        ) as rescan:
            assert_inventory_registrable(_record())

        connect.assert_called_once()
        rescan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
