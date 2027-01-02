# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Two VMs of one name, or with one BIOS UUID, are never taken for each other."""

from __future__ import annotations

import types
import unittest
from unittest.mock import Mock, patch

from pyVmomi import vim, vmodl

from python.srv.core.mongo_db_wrapper import RESOURCES_BY_HV
from python.srv.plugins.vcenter import vcenter_replica
from python.srv.plugins.vcenter.vcenter import VCenterNode
from python.srv.plugins.vcenter.vcenter_identity import FoundVm, inventory_ids, recorded_identity, with_recorded_uuids
from python.srv.services.discovery import build_vcenter_resources
from python.srv.services.engine import restore_targets
from python.tests.srv.vcenter.test_node import _fake_healthy_vm, _FakeServiceInstance

SOURCE = FoundVm("vm-10", "bios-1", "instance-10", "web")
CLONE = FoundVm("vm-20", "bios-1", "instance-20", "web-clone")


def _record(vm: FoundVm, name: str | None = None) -> dict[str, str]:
    return {"name": name or vm.name, "instance_uuid": vm.instance_uuid, "moref": vm.moref}


class InventoryIdTests(unittest.TestCase):
    def test_a_vm_of_its_own_keeps_its_bios_uuid_as_id(self) -> None:
        other = FoundVm("vm-11", "bios-2", "instance-11", "web")

        self.assertEqual(inventory_ids([SOURCE, other], {}), ["bios-1", "bios-2"])

    def test_a_clone_with_the_bios_uuid_of_its_source_gets_its_instance_uuid(self) -> None:
        for found in ([SOURCE, CLONE], [CLONE, SOURCE]):
            with self.subTest(first=found[0].name):
                ids = dict(zip([vm.name for vm in found], inventory_ids(found, {"bios-1": _record(SOURCE)}), strict=True))

                self.assertEqual(ids, {"web": "bios-1", "web-clone": "instance-20"})

    def test_a_record_from_before_the_upgrade_stays_with_the_vm_of_its_name(self) -> None:
        known = {"bios-1": {"name": "web-clone", "instance_uuid": None, "moref": None}}

        self.assertEqual(inventory_ids([SOURCE, CLONE], known), ["instance-10", "bios-1"])

    def test_without_a_record_the_vm_registered_first_gets_the_bios_uuid(self) -> None:
        older = FoundVm("vm-9", "bios-1", "instance-9", "web-old")

        self.assertEqual(inventory_ids([SOURCE, older], {}), ["instance-10", "bios-1"])

    def test_a_clone_keeps_its_own_id_after_its_source_is_deleted(self) -> None:
        known = {"bios-1": _record(SOURCE), "instance-20": _record(CLONE)}

        self.assertEqual(inventory_ids([CLONE], known), ["instance-20"])

    def test_a_clone_not_seen_before_does_not_get_the_id_of_its_deleted_source(self) -> None:
        self.assertEqual(inventory_ids([CLONE], {"bios-1": _record(SOURCE)}), ["instance-20"])

    def test_a_record_without_instance_uuid_goes_to_the_one_vm_with_its_bios_uuid_under_any_name(self) -> None:
        known = {"bios-1": {"name": "web", "instance_uuid": None, "moref": None}}

        self.assertEqual(inventory_ids([SOURCE._replace(name="web-renamed")], known), ["bios-1"])

    def test_a_vm_given_another_instance_uuid_keeps_its_id(self) -> None:
        self.assertEqual(inventory_ids([SOURCE._replace(instance_uuid="instance-99")], {"bios-1": _record(SOURCE)}), ["bios-1"])

    def test_a_vm_keeps_its_id_when_it_is_renamed_registered_again_or_given_another_bios_uuid(self) -> None:
        changed = FoundVm("vm-77", "bios-9", "INSTANCE-10", "web-renamed")

        self.assertEqual(inventory_ids([changed], {"bios-1": _record(SOURCE)}), ["bios-1"])

    def test_vms_that_share_both_uuids_still_have_a_record_each(self) -> None:
        copies = [FoundVm(str(number), "bios-1", "instance-10", "web") for number in (3, 1, 2)]

        ids = inventory_ids(copies, {})

        self.assertEqual(ids, ["bios-1-3", "bios-1", "instance-10"])
        known = {vm_id: _record(vm) for vm, vm_id in zip(copies, ids, strict=True)}
        self.assertEqual(inventory_ids(copies[::-1], known), ids[::-1])


class RecordedUuidTests(unittest.TestCase):
    def test_a_vm_without_uuids_gets_the_instance_uuid_of_its_record(self) -> None:
        unread = FoundVm("vm-10", "", "", "web")

        self.assertEqual(with_recorded_uuids([unread, CLONE], {"bios-1": _record(SOURCE)}), [unread._replace(instance_uuid="instance-10"), CLONE])

    def test_another_vm_under_a_reused_moref_does_not_get_it(self) -> None:
        other = FoundVm("vm-10", "", "", "db")

        self.assertEqual(with_recorded_uuids([other], {"bios-1": _record(SOURCE)}), [other])


class RecordedIdentityTests(unittest.TestCase):
    def test_a_record_names_its_vm_by_moref_and_instance_uuid(self) -> None:
        resource = {"external_id": "bios-1", "payload": {"moref": "vm-10", "instance_uuid": "instance-10"}}

        self.assertEqual(recorded_identity(resource), {"moref": "vm-10", "instance_uuid": "instance-10"})

    def test_a_record_from_before_the_upgrade_has_the_bios_uuid_alone(self) -> None:
        self.assertEqual(recorded_identity({"external_id": "bios-1", "payload": {}}), {"bios_uuid": "bios-1"})


class _Vcenter:
    """A vCenter's VMs as (MoRef, BIOS UUID, instance UUID, name), read through pyVmomi's own objects."""

    def __init__(self, *vms: FoundVm) -> None:
        self.vms = {vm.moref: vm for vm in vms}
        self.faults: list[Exception] = []
        self.properties: dict[str, object] = {}
        self.searchIndex = types.SimpleNamespace(FindByUuid=self.find_one, FindAllByUuid=self.find_all)

    def RetrieveContent(self) -> _Vcenter:
        return self

    @property
    def _stub(self) -> _Vcenter:
        return self

    def InvokeAccessor(self, managed: object, info: object) -> object:
        if self.faults:
            raise self.faults.pop(0)
        vm = self.vms.get(managed._moId)
        if vm is None:
            raise vmodl.fault.ManagedObjectNotFound()
        config = types.SimpleNamespace(uuid=vm.bios_uuid, instanceUuid=vm.instance_uuid, name=vm.name)
        return {"name": vm.name, "summary": types.SimpleNamespace(config=config), **self.properties}[info.name]

    def find_all(self, *, datacenter: object, uuid: str, vmSearch: bool, instanceUuid: bool) -> list[object]:
        return [
            vim.VirtualMachine(vm.moref, self)
            for vm in self.vms.values()
            if (vm.instance_uuid if instanceUuid else vm.bios_uuid) == uuid
        ]

    def find_one(self, **asked: object) -> object | None:
        return next(iter(self.find_all(**asked)), None)


class SessionVmTests(unittest.TestCase):
    def node(self, *vms: FoundVm) -> VCenterNode:
        node = VCenterNode("vc.local", "administrator", "secret")
        node.si = _Vcenter(*vms)
        node._named_objects = lambda kinds, root=None: [  # type: ignore[method-assign]
            (vim.VirtualMachine(vm.moref, node.si), vm.name) for vm in node.si.vms.values()
        ]
        return node

    def test_every_call_of_a_session_works_on_the_vm_of_its_record_and_not_on_its_namesake(self) -> None:
        namesake = FoundVm("vm-5", "bios-5", "instance-5", "web")
        node = self.node(namesake, SOURCE)
        self.assertEqual(node._get_vm("web")._moId, "vm-5")

        self.assertEqual(node.use_vm("web", moref="vm-10", instance_uuid="instance-10"), "vm-10")

        self.assertEqual(node._get_vm("web")._moId, "vm-10")
        self.assertIsNone(node._get_vm("other"))

    def test_a_vm_renamed_since_the_scan_is_still_found(self) -> None:
        node = self.node(SOURCE._replace(name="web-renamed"))

        self.assertEqual(node.use_vm("web", moref="vm-10", instance_uuid="instance-10"), "vm-10")
        self.assertEqual(node._get_vm("web").name, "web-renamed")

    def test_a_vm_registered_again_is_found_by_its_instance_uuid(self) -> None:
        reused = FoundVm("vm-10", "bios-5", "instance-5", "db")
        again = SOURCE._replace(moref="vm-31")

        for vms in ((again,), (reused, again)):
            with self.subTest(reused=len(vms) > 1):
                self.assertEqual(self.node(*vms).use_vm("web", moref="vm-10", instance_uuid="instance-10"), "vm-31")

    def test_another_vm_that_took_the_name_is_not_used(self) -> None:
        node = self.node(FoundVm("vm-40", "bios-1", "instance-40", "web"))

        with self.assertRaisesRegex(ValueError, "'web' is not on vc.local any more: no VM there has its instance UUID instance-10"):
            node.use_vm("web", moref="vm-10", instance_uuid="instance-10")

    def test_a_vm_deleted_during_the_session_is_not_found_again_by_name(self) -> None:
        node = self.node(SOURCE, FoundVm("vm-5", "bios-5", "instance-5", "web"))
        node.use_vm("web", moref="vm-10", instance_uuid="instance-10")

        del node.si.vms["vm-10"]

        self.assertIsNone(node._get_vm("web"))

    def test_a_vm_is_found_by_its_moref_without_a_listing_of_all_vms(self) -> None:
        node = self.node(SOURCE, CLONE)
        node._named_objects = Mock(side_effect=AssertionError("listed all VMs"))  # type: ignore[method-assign]

        self.assertEqual(node._get_vm_by_moref("vm-20").name, "web-clone")
        self.assertIsNone(node._get_vm_by_moref("vm-404"))
        self.assertIsNone(node._get_vm_by_moref(""))

    def test_a_vm_the_account_may_not_see_is_not_found_by_its_moref(self) -> None:
        node = self.node(SOURCE)
        node.si.faults = [vim.fault.NoPermission()]

        self.assertIsNone(node._get_vm_by_moref("vm-10"))

    def test_an_expired_session_signs_in_again_for_a_lookup_by_moref(self) -> None:
        node = self.node(SOURCE)
        node.si.faults = [vim.fault.NotAuthenticated()]
        node.reauthenticate = Mock()  # type: ignore[method-assign]

        self.assertEqual(node._get_vm_by_moref("vm-10")._moId, "vm-10")
        node.reauthenticate.assert_called_once_with()

    def test_an_expired_session_does_not_pass_for_a_vm_that_is_gone(self) -> None:
        node = self.node(SOURCE)
        node.reauthenticate = Mock()  # type: ignore[method-assign]
        node.get_service_type = lambda: "VirtualCenter"  # type: ignore[method-assign]
        node._wait_for_task = Mock()  # type: ignore[method-assign]
        destroy = Mock()

        node.si.faults = [vim.fault.NotAuthenticated()]
        with patch.object(vcenter_replica, "_state", side_effect=lambda vm: {"vm_id": vm._moId}):
            node.si.properties["config"] = types.SimpleNamespace()
            self.assertEqual(vcenter_replica.find_replica(node, "vm-10"), {"vm_id": "vm-10"})
        node.si.faults = [vim.fault.NotAuthenticated()]
        node.si.properties["runtime"] = types.SimpleNamespace(powerState="poweredOff")
        with patch.object(vim.VirtualMachine, "Destroy_Task", destroy, create=True):
            node.destroy_vm("web", vm_moref="vm-10")

        destroy.assert_called_once_with()
        self.assertEqual(node.reauthenticate.call_count, 2)

    def test_the_vm_a_restore_created_is_the_one_its_later_calls_work_on(self) -> None:
        node = self.node(FoundVm("vm-5", "bios-5", "instance-5", "web"), SOURCE)

        with patch.object(node, "_create_vm_shell", return_value={"vm_moref": "vm-10"}):
            node.create_vm_shell(vm_name="web")
        node._named_objects = Mock(side_effect=AssertionError("listed all VMs"))  # type: ignore[method-assign]

        self.assertEqual(node._get_vm("web")._moId, "vm-10")
        del node.si.vms["vm-10"]
        self.assertIsNone(node._get_vm("web"))

    def test_a_creation_looks_for_the_name_among_all_vms_again(self) -> None:
        node = self.node(SOURCE, FoundVm("vm-5", "bios-5", "instance-5", "web"))
        node.use_vm("web", moref="vm-10", instance_uuid="instance-10")
        del node.si.vms["vm-10"]

        def create(**_kwargs: object) -> dict[str, object]:
            raise ValueError(f"taken by {node._get_vm('web')._moId}")

        with patch.object(node, "_create_vm_shell", create), self.assertRaisesRegex(ValueError, "taken by vm-5"):
            node.create_vm_shell(vm_name="web")
        self.assertEqual(node._get_vm("web")._moId, "vm-5")

    def test_an_old_record_finds_its_vm_by_bios_uuid_and_then_by_name(self) -> None:
        namesake = FoundVm("vm-5", "bios-5", "instance-5", "web")

        self.assertEqual(self.node(namesake, SOURCE).use_vm("web", bios_uuid="bios-1"), "vm-10")
        self.assertEqual(self.node(CLONE, SOURCE).use_vm("web", bios_uuid="bios-1"), "vm-10")
        self.assertEqual(self.node(SOURCE).use_vm("web", bios_uuid="not-known"), "vm-10")

    def test_an_old_record_that_fits_two_vms_asks_for_a_rescan(self) -> None:
        node = self.node(SOURCE, CLONE._replace(name="web"))

        with self.assertRaisesRegex(ValueError, "2 VMs on vc.local are named 'web'.*Run inventory rescan"):
            node.use_vm("web", bios_uuid="bios-1")

    def test_an_old_record_of_a_vm_that_is_gone_says_so(self) -> None:
        with self.assertRaisesRegex(ValueError, "VM 'web' not found on vc.local"):
            self.node().use_vm("web", bios_uuid="bios-1")


class ScanTests(unittest.TestCase):
    HV = {
        "id": "inv-identity",
        "name": "vc",
        "endpoint": "vc.local",
        "metadata": {"host": "vc.local", "credentials": {"username": "administrator", "password": "secret"}},
    }

    def scan(self, *vms: FoundVm, inaccessible: FoundVm | None = None, config_has_uuids: bool = True) -> dict[tuple[str, str], dict]:
        fakes = []
        for vm in vms:
            fake = _fake_healthy_vm(name=vm.name, uuid=vm.bios_uuid)
            fake._moId, fake.summary.config.instanceUuid = vm.moref, vm.instance_uuid
            if vm == inaccessible:
                fake.summary.config.uuid = fake.summary.config.instanceUuid = None
                fake.summary.runtime.connectionState = "inaccessible"
                if config_has_uuids:
                    fake.config.uuid, fake.config.instanceUuid = vm.bios_uuid, vm.instance_uuid
            fakes.append(fake)
        node = VCenterNode("vc.local", "administrator", "secret")
        node.connect = lambda: setattr(node, "si", _FakeServiceInstance(fakes))  # type: ignore[method-assign]
        node.disconnect = lambda: None  # type: ignore[method-assign]
        node.list_hosts = list  # type: ignore[method-assign]
        with patch("python.srv.plugins.vcenter.vcenter.VCenterNode", lambda *args, **kwargs: node):
            resources = build_vcenter_resources(self.HV)
        found = {(item["resource_type"], str(item["external_id"])): item for item in resources}
        self.assertEqual(len(found), len(resources))
        RESOURCES_BY_HV["inv-identity"] = found
        self.addCleanup(RESOURCES_BY_HV.pop, "inv-identity", None)
        return found

    def test_vms_with_one_bios_uuid_have_records_disks_and_adapters_of_their_own(self) -> None:
        found = self.scan(CLONE, SOURCE)

        vms = {key[1]: item for key, item in found.items() if key[0] == "virtual_machine"}
        self.assertEqual({vm_id: item["name"] for vm_id, item in vms.items()}, {"bios-1": "web", "instance-20": "web-clone"})
        self.assertEqual(
            (vms["instance-20"]["payload"]["moref"], vms["instance-20"]["payload"]["instance_uuid"]), ("vm-20", "instance-20")
        )
        for kind in ("disk", "network_adapter"):
            owners = sorted(item["payload"]["vm_id"] for key, item in found.items() if key[0] == kind)
            self.assertEqual(owners, ["bios-1", "instance-20"], kind)

    def test_the_next_scan_keeps_the_ids_when_the_source_is_gone(self) -> None:
        self.scan(SOURCE, CLONE)

        found = self.scan(CLONE)

        self.assertEqual([key[1] for key in found if key[0] == "virtual_machine"], ["instance-20"])

    def test_an_inaccessible_vm_keeps_its_id_and_its_instance_uuid(self) -> None:
        for config_has_uuids in (True, False):
            with self.subTest(config_has_uuids=config_has_uuids):
                self.scan(SOURCE, CLONE)

                found = self.scan(SOURCE, CLONE, inaccessible=SOURCE, config_has_uuids=config_has_uuids)

                vms = {key[1]: item for key, item in found.items() if key[0] == "virtual_machine"}
                self.assertEqual({vm_id: item["name"] for vm_id, item in vms.items()}, {"bios-1": "web", "instance-20": "web-clone"})
                self.assertEqual(vms["bios-1"]["payload"]["instance_uuid"], "instance-10")
                self.assertEqual(vms["bios-1"]["payload"]["connection_state"], "inaccessible")

    def test_a_vm_found_inaccessible_in_the_first_scan_has_its_bios_uuid_as_id(self) -> None:
        found = self.scan(SOURCE, inaccessible=SOURCE)

        self.assertEqual([key[1] for key in found if key[0] == "virtual_machine"], ["bios-1"])

    def test_a_record_kept_under_the_moref_gets_the_bios_uuid_back(self) -> None:
        RESOURCES_BY_HV["inv-identity"] = {
            ("virtual_machine", "vm-vm-10"): {"name": "web", "payload": {"moref": "vm-10", "instance_uuid": None}}
        }

        found = self.scan(SOURCE, inaccessible=SOURCE)

        self.assertEqual([key[1] for key in found if key[0] == "virtual_machine"], ["bios-1"])

    def test_a_restore_point_shows_its_own_vm_and_not_the_namesake_listed_before_it(self) -> None:
        self.scan(FoundVm("vm-5", "bios-0", "instance-5", "web"), SOURCE)

        chosen = restore_targets._find_inventory_resource("inv-identity", "virtual_machine", external_id="bios-1", name="web")

        self.assertEqual(chosen["external_id"], "bios-1")


if __name__ == "__main__":
    unittest.main()
