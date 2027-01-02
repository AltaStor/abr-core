# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS
from python.srv.core.task_pool import TaskProcessPool
from python.srv.services import rbac
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    point_records,
    repository_admin,
    restore_listing,
    restore_start,
    session_records,
)
from python.tests.srv.rbac.rbac_case import RbacApiCase

from .test_vm_description import manifest

CATALOGS = (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)
TIB = 1 << 40
HOSTS = {
    # platform: host, datastore, networks
    "mock": ("mock-host", "mock-store", ["Lab", "Backup"]),
    "proxmox-ve": ("pve-1", "local-lvm", ["vmbr0", "vmbr1"]),
    "vsphere": ("esx-1", "datastore1", ["VM Network", "internal"]),
}
SOURCES = {
    # platform: recorded manifest, networks of its adapters
    "vsphere": ("vsphere-windows", ["VM Network", "internal"]),
    "proxmox-ve": ("pve-guest-agent", ["vmbr0"]),
}


class CrossPlatformCase(RbacApiCase):
    """A catalog with one inventory of each platform and restore points made on them."""

    def setUp(self) -> None:
        super().setUp()
        for catalog in CATALOGS:
            catalog.clear()
        self.addCleanup(lambda: [catalog.clear() for catalog in CATALOGS])
        self.folder = Path(tempfile.mkdtemp())
        self.repository = repository_admin.create_repository_record(
            {"name": "RepoA", "type": "local", "path": tempfile.mkdtemp()}
        )
        self.inventories = {platform: self.inventory(platform) for platform in HOSTS}

    def inventory(self, platform: str) -> dict[str, Any]:
        host, datastore, networks = HOSTS[platform]
        record = {
            "id": f"inv-{platform}",
            "name": f"{platform}-lab",
            "kind": "vcenter" if platform == "vsphere" else platform,
            "host": "192.0.2.1",
            "status": "online",
        }
        HYPERVISORS[record["id"]] = record
        RESOURCES_BY_HV[record["id"]] = {
            ("host", host): {
                "resource_type": "host",
                "external_id": host,
                "name": host,
                "payload": {
                    "datastores": [datastore],
                    "datastore_details": {datastore: {"free_bytes": 10 * TIB, "capacity_bytes": 20 * TIB}},
                    "networks": networks,
                },
                "discovered_at": datetime.now(timezone.utc).isoformat(),
            }
        }
        return record

    def point(self, platform: str) -> str:
        recorded = manifest(SOURCES[platform][0])
        point_id = f"rp-{platform}"
        path = self.folder / f"{point_id}.json"
        path.write_text(json.dumps(recorded), encoding="utf-8")
        BACKUPS[point_id] = point_records.normalize_backup_point(
            {
                "id": point_id,
                "chain_id": f"chain-{platform}",
                "vm_id": "vm-1",
                "vm_name": "web-01",
                "hypervisor_kind": recorded["hypervisor_kind"],
                "inventory_id": f"inv-{platform}",
                "inventory_name": f"{platform}-lab",
                "repository_id": self.repository["id"],
                "repository_name": self.repository["name"],
                "execution_type": "ActiveFull",
                "created_at": "2026-12-07T10:00:00+00:00",
                "artifact": {"manifest_path": str(path), "backup_root": str(self.folder)},
                "status": "available",
            }
        )
        return point_id

    def request(self, source: str, target: str, conversion: dict[str, Any] | None, **options: Any) -> dict[str, Any]:
        """A request that maps the networks of the VM in their order, unless options say otherwise."""
        host, datastore, networks = HOSTS[target]
        body = {
            "restore_point_id": self.point(source),
            "target_inventory_id": f"inv-{target}",
            "target_host": host,
            "target_datastore": datastore,
            "target_vm_name": "web-01-moved",
            "network_map": [f"{name}={network}" for name, network in zip(SOURCES[source][1], networks)],
            **options,
        }
        return body if conversion is None else {**body, "conversion": conversion}

    def refusal(self, body: dict[str, Any]) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            restore_start.plan_restore_session(body)
        return caught.exception


class PlanTests(CrossPlatformCase):
    def test_the_restore_goes_to_the_other_platform_with_the_choices_it_was_given(self) -> None:
        conversion = {"network": "dhcp", "install_tools": False, "accept_warnings": True}

        task, _point, summary = restore_start.plan_restore_session(self.request("vsphere", "mock", conversion))

        chosen = task["parameters"]["conversion"]
        self.assertEqual((chosen["source_platform"], chosen["target_platform"]), ("vsphere", "mock"))
        self.assertEqual((chosen["mode"], chosen["network"]), ("adapt", "dhcp"))
        self.assertEqual((chosen["remove_tools"], chosen["install_tools"]), (True, False))
        self.assertEqual((task["parameters"]["firmware"], task["parameters"]["preserve_mac_addresses"]), ("efi", False))
        self.assertEqual(task["hypervisor_id"], "inv-mock")
        self.assertIn("from VMware to ", summary)
        self.assertIn("switched to DHCP, new MAC addresses", summary)
        self.assertEqual([stage["name"] for stage in task["result"]["conversion"]["stages"]], ["restore", "adapt"])

    def test_without_a_conversion_the_point_goes_back_to_its_platform_alone(self) -> None:
        refusal = self.refusal(self.request("vsphere", "proxmox-ve", None))

        self.assertEqual((refusal.status_code, refusal.code), (422, "restore_option_unsupported"))
        self.assertIn("only be restored to a VMware inventory without a conversion", refusal.message)

    def test_a_conversion_to_the_same_platform_is_refused(self) -> None:
        refusal = self.refusal(self.request("vsphere", "vsphere", {}))

        self.assertEqual((refusal.status_code, refusal.code), (422, "invalid_conversion"))
        self.assertIn("is VMware as the restore point is", refusal.message)

    def test_it_makes_a_new_vm_in_an_inventory_the_user_names(self) -> None:
        in_place = {
            "restore_point_id": self.point("vsphere"),
            "restore_mode": "in_place",
            "force": True,
            "conversion": {},
        }
        self.assertIn("it has no in-place form", self.refusal(in_place).message)

        unnamed = {"restore_point_id": self.point("vsphere"), "target_vm_name": "web-01-moved", "conversion": {}}
        self.assertIn("requires the target inventory", self.refusal(unnamed).message)

    def test_the_firmware_is_never_left_to_the_target(self) -> None:
        refusal = self.refusal(self.request("vsphere", "mock", {}, preserve_firmware=False))

        self.assertEqual(refusal.code, "invalid_conversion")
        self.assertIn("keeps the firmware", refusal.message)

    def test_warnings_have_to_be_accepted_and_then_stand_in_the_session(self) -> None:
        refusal = self.refusal(self.request("vsphere", "mock", {}))

        self.assertEqual((refusal.status_code, refusal.code), (409, "conversion_not_confirmed"))
        codes = [item["code"] for item in refusal.details["report"]["warnings"]]
        self.assertIn("windows_activation", codes)

        task, _point, _summary = restore_start.plan_restore_session(
            self.request("vsphere", "mock", {"accept_warnings": True})
        )
        accepted = [item["code"] for item in task["parameters"]["conversion"]["accepted"]]
        self.assertEqual(accepted, codes)

    def test_a_refused_restore_starts_with_no_confirmation(self) -> None:
        refusal = self.refusal(self.request("vsphere", "proxmox-ve", {"accept_warnings": True}))

        self.assertEqual((refusal.status_code, refusal.code), (409, "conversion_refused"))
        self.assertIn("cannot write a VM of another platform to Proxmox VE yet", refusal.message)
        self.assertFalse(refusal.details["report"]["allowed"])

    def test_mac_addresses_of_a_proxmox_ve_point_can_be_kept_on_another_platform(self) -> None:
        body = self.request("proxmox-ve", "mock", {"accept_warnings": True}, preserve_mac_addresses=True)

        task, _point, summary = restore_start.plan_restore_session(body)

        self.assertTrue(task["parameters"]["preserve_mac_addresses"])
        self.assertIn("MAC addresses kept", summary)

    def test_the_setting_of_the_server_keeps_them_when_the_user_does_not_choose(self) -> None:
        with patch.dict("os.environ", {"ALTASTOR_CROSS_RESTORE_MAC_ADDRESSES": "keep"}):
            report = restore_start.check_conversion(self.request("proxmox-ve", "mock", {}))
            chosen = restore_start.check_conversion(
                self.request("proxmox-ve", "mock", {}, preserve_mac_addresses=False)
            )

        self.assertTrue(report["conversion"]["preserve_mac_addresses"])
        self.assertFalse(chosen["conversion"]["preserve_mac_addresses"])

    def test_a_cluster_role_is_for_a_hyperv_target(self) -> None:
        refusal = self.refusal(self.request("vsphere", "mock", {}, cluster_role=True))

        self.assertEqual(refusal.code, "restore_option_unsupported")


class NetworkTests(CrossPlatformCase):
    def landed(self, source: str, target: str, **options: Any) -> list[str | None]:
        report = restore_start.check_conversion(self.request(source, target, {}, **options))
        return [adapter["target_network"] for adapter in report["target_vm"]["adapters"]]

    def test_each_adapter_goes_to_the_network_its_source_network_is_mapped_to(self) -> None:
        self.assertEqual(
            self.landed("vsphere", "proxmox-ve", network_map=["VM Network=vmbr1", "internal=vmbr0"]), ["vmbr1", "vmbr0"]
        )

    def test_an_adapter_can_have_a_network_of_its_own(self) -> None:
        mapped = {"network_map": ["VM Network=vmbr0", "internal=vmbr0"], "nic_network_map": ["Network adapter 2=vmbr1"]}
        self.assertEqual(self.landed("vsphere", "proxmox-ve", **mapped), ["vmbr0", "vmbr1"])

    def test_a_network_of_the_source_is_no_network_of_the_target(self) -> None:
        # A PVE cluster has no "VM Network", so mapping the source network to itself must not pass.
        with self.assertRaises(ApiError) as caught:
            self.landed("vsphere", "proxmox-ve", network_map=["VM Network=VM Network", "internal=vmbr0"])
        self.assertIn("VM Network", caught.exception.message)

    def test_a_network_nobody_mapped_is_named_and_not_guessed(self) -> None:
        with self.assertRaises(ApiError) as caught:
            self.landed("vsphere", "proxmox-ve", network_map=["VM Network=vmbr0"])
        self.assertEqual(caught.exception.details["networks"], ["internal"])


class VlanTests(CrossPlatformCase):
    def report(self, source: str, target: str, *vlans: str) -> dict[str, Any]:
        return restore_start.check_conversion(self.request(source, target, {"adapter_vlans": list(vlans)}))

    def vlans(self, report: dict[str, Any]) -> list[int | None]:
        return [adapter["vlan"] for adapter in report["target_vm"]["adapters"]]

    def test_each_adapter_of_a_vsphere_vm_can_be_given_its_vlan(self) -> None:
        report = self.report("vsphere", "proxmox-ve", "Network adapter 1=12", "network adapter 2=none")

        self.assertEqual(self.vlans(report), [12, None])
        self.assertEqual(
            report["conversion"]["adapter_vlans"],
            [{"adapter": "Network adapter 1", "vlan": 12}, {"adapter": "Network adapter 2", "vlan": None}],
        )
        self.assertNotIn("vlan_not_recorded", [item["code"] for item in report["warnings"]])

    def test_a_vsphere_adapter_without_a_choice_has_no_vlan_and_the_report_says_so(self) -> None:
        report = self.report("vsphere", "proxmox-ve", "Network adapter 1=12")

        self.assertEqual(self.vlans(report), [12, None])
        text = next(item["text"] for item in report["warnings"] if item["code"] == "vlan_not_recorded")
        self.assertIn("does not record it: Network adapter 2 will have none", text)

    def test_the_port_group_has_the_vlan_on_vmware(self) -> None:
        self.assertEqual(self.report("proxmox-ve", "vsphere")["conversion"]["adapter_vlans"], [])

        with self.assertRaises(ApiError) as caught:
            self.report("proxmox-ve", "vsphere", "net0=12")
        self.assertEqual(caught.exception.code, "invalid_conversion")
        self.assertIn("map the adapter to a network with that VLAN", caught.exception.message)

    def test_an_unknown_adapter_and_an_impossible_vlan_are_refused(self) -> None:
        for choice, reason in (
            ("Network adapter 9=12", "names an adapter this restore point does not carry: Network adapter 9"),
            ("Network adapter 1=4095", "must be 1 to 4094, or none"),
            ("Network adapter 1=0", "must be 1 to 4094, or none"),
            ("Network adapter 1=office", "must be 1 to 4094, or none"),
        ):
            with self.subTest(choice=choice), self.assertRaises(ApiError) as caught:
                self.report("vsphere", "proxmox-ve", choice)
            self.assertEqual(caught.exception.status_code, 422)
            self.assertIn(reason, caught.exception.message)

    def test_the_session_keeps_the_vlans(self) -> None:
        body = self.request("vsphere", "mock", {"adapter_vlans": ["Network adapter 2=7"], "accept_warnings": True})
        task, _point, _summary = restore_start.plan_restore_session(body)

        self.assertEqual([item["vlan"] for item in task["parameters"]["conversion"]["adapter_vlans"]], [None, 7])


class ContextTests(CrossPlatformCase):
    def test_the_context_of_a_point_names_the_inventories_of_other_platforms(self) -> None:
        targets = restore_listing.get_restore_context(self.point("vsphere"))["targets"]

        self.assertEqual([item["name"] for item in targets["inventories"]], ["vsphere-lab"])
        others = {item["name"] for item in targets["other_platform_inventories"]}
        self.assertEqual(others, {"mock-lab", "proxmox-ve-lab"})

    def test_the_context_for_one_of_them_holds_its_choices(self) -> None:
        context = restore_listing.get_restore_context(self.point("vsphere"), "inv-proxmox-ve")

        self.assertEqual([item["name"] for item in context["targets"]["inventories"]], ["proxmox-ve-lab"])
        self.assertEqual({item["name"] for item in context["targets"]["networks"]}, {"vmbr0", "vmbr1"})
        conversion = context["conversion"]
        self.assertEqual([item["id"] for item in conversion["disk_controllers"]], ["virtio-scsi", "sata"])
        self.assertEqual([item["id"] for item in conversion["adapter_models"]], ["virtio", "e1000e"])
        self.assertEqual((conversion["defaults"]["mode"], conversion["defaults"]["network"]), ("adapt", "keep"))
        self.assertTrue(conversion["supports_adapter_vlans"])
        self.assertTrue(context["capabilities"]["supports_preserve_mac"])
        self.assertFalse(context["capabilities"]["supports_in_place_restore"])

    def test_a_proxmox_ve_point_can_keep_its_mac_addresses_on_another_platform_alone(self) -> None:
        point = self.point("proxmox-ve")

        at_home = restore_listing.get_restore_context(point)
        elsewhere = restore_listing.get_restore_context(point, "inv-vsphere")

        self.assertIsNone(at_home["conversion"])
        self.assertFalse(at_home["capabilities"]["supports_preserve_mac"])
        self.assertTrue(elsewhere["capabilities"]["supports_preserve_mac"])
        self.assertFalse(elsewhere["conversion"]["supports_adapter_vlans"])


class SessionTests(CrossPlatformCase):
    def run_session(self, conversion: dict[str, Any], **options: Any) -> dict[str, Any]:
        """Runs a restore to the mock platform to its end, and answers its session."""
        from python.srv.core.task_executor import run_task

        ended: Future = Future()
        body = self.request("vsphere", "mock", {"accept_warnings": True, **conversion}, **options)
        session_id = restore_start.restore_start(body)["restore_session_id"]
        pool = TaskProcessPool(worker_count=1)
        with patch("python.srv.services.mock_backup_emulator.MockBackupEmulator._pick_duration", return_value=0.01):
            ended.set_result(
                run_task(
                    dict(TASKS[session_id]), progress_callback=lambda update: pool._report_progress(session_id, update)
                )
            )
        pool._futures[ended] = (session_id, "restore", None)
        pool._complete_task(ended)
        return session_records.session_to_dto(TASKS[session_id])

    def stages(self, session: dict[str, Any]) -> list[tuple[str, str]]:
        return [(stage["name"], stage["state"]) for stage in session["conversion"]["stages"]]

    def test_a_restore_goes_through_its_stages(self) -> None:
        session = self.run_session({"wait_for_first_boot": True}, power_on=True)

        self.assertEqual(session["state"], "completed")
        self.assertEqual(self.stages(session), [("restore", "done"), ("adapt", "done"), ("first_boot", "done")])
        for stage in session["conversion"]["stages"]:
            self.assertTrue(stage["started_at"] and stage["finished_at"])
        self.assertEqual(session["conversion"]["target_platform"], "mock")
        self.assertIn("Accepted: Windows may ask for its activation", str(session["logs"]))

    def test_disk_only_has_one_stage(self) -> None:
        self.assertEqual(self.stages(self.run_session({"mode": "disk_only"})), [("restore", "done")])

    def test_a_failed_restore_says_in_which_stage(self) -> None:
        with patch(
            "python.srv.services.mock_backup_emulator.MockBackupEmulator.restore",
            side_effect=RuntimeError("no space left"),
        ):
            session = self.run_session({})

        self.assertEqual(session["state"], "failed")
        self.assertEqual(self.stages(session), [("restore", "failed"), ("adapt", "pending")])

    def test_a_stopped_restore_says_in_which_stage(self) -> None:
        def stop_requested(_emulator: Any, task: dict[str, Any], progress_callback: Any) -> dict[str, Any]:
            TASKS[task["id"]] = {**TASKS[task["id"]], "cancel_requested": True}
            progress_callback({"message": "Writing disk 1 of 2"})
            return {}

        with patch("python.srv.services.mock_backup_emulator.MockBackupEmulator.restore", stop_requested):
            session = self.run_session({})

        self.assertEqual(session["state"], "stopped")
        self.assertEqual(self.stages(session), [("restore", "stopped"), ("adapt", "pending")])
        self.assertEqual(session["conversion"]["stages"][0]["finished_at"], session["finished_at"])

    def test_a_restore_without_conversion_has_no_stages(self) -> None:
        task, _point, _summary = restore_start.plan_restore_session(self.request("vsphere", "vsphere", None))

        self.assertNotIn("conversion", session_records.session_to_dto(task))

    def test_no_platform_but_the_mock_one_runs_such_a_task(self) -> None:
        from python.srv.plugins.pve.pve import PveNode

        with self.assertRaisesRegex(Exception, "restore_converted"):
            PveNode.restore_converted(PveNode.__new__(PveNode), {})


class ApiTests(CrossPlatformCase):
    def post(self, path: str, role: str, body: dict[str, Any]):
        return self.client.post(f"/api/v1/restore/{path}", json=body, headers=self.headers(role))

    def test_the_report_comes_from_the_request_of_a_start_and_starts_nothing(self) -> None:
        answer = self.post("preflight", rbac.RESTORE_OPERATOR, self.request("vsphere", "proxmox-ve", {}))

        self.assertEqual(answer.status_code, 200, answer.text)
        report = answer.json()
        self.assertEqual((report["allowed"], report["needs_confirmation"]), (False, True))
        self.assertEqual([item["code"] for item in report["refusals"]], ["target_not_ready"])
        self.assertEqual(report["guest"]["family"], "windows")
        self.assertEqual(
            [disk["target_datastore"] for disk in report["target_vm"]["disks"]], ["local-lvm", "local-lvm"]
        )
        self.assertEqual(TASKS, {})

    def test_a_request_without_a_conversion_has_no_report(self) -> None:
        answer = self.post("preflight", rbac.RESTORE_OPERATOR, self.request("vsphere", "vsphere", None))

        self.assertEqual((answer.status_code, answer.json()["error"]["code"]), (422, "invalid_conversion"))

    def test_a_start_is_recorded_with_its_platforms_and_choices(self) -> None:
        answer = self.post("start", rbac.RESTORE_OPERATOR, self.request("vsphere", "mock", {"accept_warnings": True}))

        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()["conversion"]["target_platform"], "mock")
        record = self.audit(function_id="restore.start")[-1]
        self.assertEqual(record["details"]["conversion"]["source_platform"], "vsphere")
        self.assertEqual(record["details"]["conversion"]["network"], "keep")
        self.assertEqual(record["target"]["type"], "restore_point")

    def test_a_role_without_the_right_restores_to_the_same_platform_alone(self) -> None:
        created = self.client.post(
            "/api/v1/roles",
            json={"name": "Night shift", "allowed_functions": ["restore.view", "restore.start"]},
            headers=self.headers(rbac.ADMINISTRATOR),
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.create_user("nina", created.json()["id"])
        self.tokens["night"] = self.login("nina", "RolePassw0rd!")

        for path in ("start", "preflight"):
            with self.subTest(path=path):
                answer = self.post(path, "night", self.request("vsphere", "mock", {"accept_warnings": True}))
                self.assertEqual(answer.status_code, 403, answer.text)
                self.assertEqual(answer.json()["error"]["details"]["function_id"], "restore.cross_platform")
        self.assertEqual(TASKS, {})

        answer = self.post("start", "night", self.request("vsphere", "vsphere", None))
        self.assertEqual(answer.status_code, 200, answer.text)

    def test_a_choice_of_the_wrong_type_is_refused(self) -> None:
        answer = self.post("start", rbac.ADMINISTRATOR, self.request("vsphere", "mock", {"accept_warnings": "yes"}))

        self.assertEqual(answer.status_code, 422, answer.text)


del CrossPlatformCase
