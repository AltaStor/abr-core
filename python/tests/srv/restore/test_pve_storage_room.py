# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
)
from python.srv.plugins.pve.pve import PveError
from python.srv.plugins.pve.pve_api import PveApiError
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import point_records, repository_admin, restore_start

CATALOGS = (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)
GIB = 1 << 30
MANIFEST = {
    "vm_external_id": "103",
    "vm_config": {"name": "app-01", "source_host": "pve-01"},
    "disks": [
        {
            "disk_label": "scsi0",
            "datastore_path": "[local-lvm] vm-103-disk-0",
            "capacity_bytes": 4 * GIB,
            "store_mode": "full",
            "logical_bytes": GIB,
        }
    ],
}


def lvm(free, own=None, kind="lvm"):
    return {"local-lvm": {"free": free, "type": kind, **({"own": own} if own is not None else {})}}


def answer(room, node=None, drives=None):
    return lambda record, asked_node, vm_id: (node or asked_node, room, drives if drives is not None else {})


class PvePreflightCase(unittest.TestCase):
    def setUp(self) -> None:
        for catalog in CATALOGS:
            catalog.clear()
        names = patch("python.srv.services.engine.restore_start.cluster_vms_named", return_value=[])
        self.names = names.start()
        self.addCleanup(names.stop)
        self.addCleanup(lambda: [catalog.clear() for catalog in CATALOGS])
        self.folder = Path(tempfile.mkdtemp())
        HYPERVISORS["inv-pve"] = {"id": "inv-pve", "name": "pve-lab", "type": "proxmox-ve", "kind": "proxmox-ve", "status": "available"}
        RESOURCES_BY_HV["inv-pve"] = {}
        RESOURCES_BY_HV["inv-pve"][("host", "pve-01")] = {
            "resource_type": "host",
            "external_id": "pve-01",
            "name": "pve-01",
            "payload": {
                "datastores": ["local-lvm"],
                "datastore_capacity": {"local-lvm": {"capacity_bytes": 20 * GIB, "free_bytes": 7 * GIB, "shared": False}},
                "status": "connected",
            },
            "discovered_at": datetime.now(timezone.utc).isoformat(),
        }
        self.repository = repository_admin.create_repository_record({"name": "RepoA", "type": "local", "path": tempfile.mkdtemp()})
        manifest = self.folder / "rp-1.json"
        manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
        BACKUPS["rp-1"] = point_records.normalize_backup_point(
            {
                "id": "rp-1",
                "chain_id": "chain-1",
                "vm_id": "pve-01/103",
                "vm_name": "app-01",
                "hypervisor_kind": "proxmox-ve",
                "inventory_id": "inv-pve",
                "inventory_name": "pve-lab",
                "repository_id": self.repository["id"],
                "repository_name": self.repository["name"],
                "execution_type": "ActiveFull",
                "created_at": "2026-12-16T10:00:00+00:00",
                "artifact": {"manifest_path": str(manifest), "backup_root": str(self.folder)},
                "status": "available",
            }
        )

    def start(self, room, in_place=False):
        reader = patch("python.srv.services.engine.restore_start.storage_room", side_effect=room)
        asked = self.room_reads = reader.start()
        self.addCleanup(reader.stop)
        if in_place:
            RESOURCES_BY_HV["inv-pve"][("virtual_machine", "103")] = {
                "resource_type": "virtual_machine",
                "external_id": "103",
                "name": "app-01",
                "payload": {},
            }
            payload = {"restore_point_id": "rp-1", "restore_mode": "in_place", "force": True}
        else:
            payload = {
                "restore_point_id": "rp-1",
                "target": {"inventory_id": "inv-pve", "host_id": "pve-01", "datastore_id": "local-lvm", "vm_name": "app-01-restored"},
            }
        return restore_start.restore_start(payload), asked


class PveStorageRoomTests(PvePreflightCase):
    def scanned(self, free):
        RESOURCES_BY_HV["inv-pve"][("host", "pve-01")]["payload"]["datastore_capacity"]["local-lvm"]["free_bytes"] = free

    def test_a_thick_storage_filled_since_the_scan_is_refused_with_the_room_the_node_has_now(self) -> None:
        with self.assertRaises(ApiError) as raised:
            self.start(answer(lvm(GIB // 2)))

        self.assertEqual((raised.exception.status_code, raised.exception.code), (409, "insufficient_datastore_space"))
        self.assertEqual(
            raised.exception.message,
            "Datastore 'local-lvm' on node pve-01 does not have enough free space for the disks that land on it: "
            "4.00 GiB required, 0.50 GiB free",
        )
        self.assertEqual(TASKS, {})

    def test_the_node_is_asked_for_its_storages_with_the_inventory_record(self) -> None:
        _, asked = self.start(answer(lvm(10 * GIB)))

        record, node, vm_id = asked.call_args.args
        self.assertEqual((record["id"], node, vm_id), ("inv-pve", "pve-01", None))

    def test_a_started_restore_carries_each_disks_size_and_data_for_the_check_before_the_vm_is_touched(self) -> None:
        result, _ = self.start(answer(lvm(10 * GIB)))

        parameters = TASKS[result["id"]]["parameters"]
        self.assertEqual(parameters["disk_room"], {"scsi0": {"capacity_bytes": 4 * GIB, "data_bytes": GIB}})
        self.assertEqual(parameters["repository_id"], self.repository["id"])

    def test_more_room_on_the_node_than_the_scan_saw_lets_the_restore_start(self) -> None:
        self.scanned(GIB)

        result, _ = self.start(answer(lvm(10 * GIB)))

        self.assertIn(result["id"], TASKS)

    def test_too_little_room_by_both_figures_is_refused_as_before(self) -> None:
        self.scanned(GIB)

        with self.assertRaises(ApiError) as raised:
            self.start(answer(lvm(2 * GIB)))

        self.assertIn("4.00 GiB required, 2.00 GiB free", raised.exception.message)

    def test_a_storage_the_node_does_not_report_keeps_the_scan_figure(self) -> None:
        result, _ = self.start(answer({}))

        self.assertIn(result["id"], TASKS)

    def test_a_thin_storage_that_has_room_for_the_data_is_not_refused_by_a_smaller_live_figure(self) -> None:
        result, _ = self.start(answer(lvm(2 * GIB, kind="lvmthin")))

        self.assertIn(result["id"], TASKS)

    def test_a_thin_storage_is_left_to_the_scan_figure_however_little_room_the_node_shows(self) -> None:
        result, _ = self.start(answer(lvm(GIB // 4, kind="lvmthin")))

        self.assertIn(result["id"], TASKS)

    def test_a_storage_the_scan_could_not_measure_is_not_judged_by_the_live_figure_alone(self) -> None:
        self.scanned(None)

        result, _ = self.start(answer(lvm(GIB // 4, kind="lvmthin")))

        self.assertIn(result["id"], TASKS)

    def test_a_node_that_cannot_tell_its_free_space_leaves_the_restore_to_the_scan_figure(self) -> None:
        for error in (PveError("connection refused"), PveApiError("GET /nodes: 503"), OSError("timed out"), ValueError("x")):
            with self.subTest(error=type(error).__name__):
                def room(record, node, vm_id, error=error):
                    raise error

                with self.assertLogs(restore_start.LOGGER, "WARNING") as logged:
                    result, _ = self.start(room)

                self.assertIn(result["id"], TASKS)
                self.assertNotIn("disk_room", TASKS[result["id"]]["parameters"])
                self.assertIn("checked against the inventory scan only", logged.output[0])
                TASKS.clear()

    def test_a_node_that_does_not_answer_in_time_leaves_the_restore_to_the_scan_figure(self) -> None:
        released = threading.Event()
        self.addCleanup(released.set)

        def slow(record, node, vm_id):
            released.wait(5)
            return node, lvm(0), {}

        with patch.object(restore_start, "ROOM_READ_BUDGET_SECONDS", 0.2), self.assertLogs(restore_start.LOGGER, "WARNING") as logged:
            result, _ = self.start(slow)

        self.assertIn(result["id"], TASKS)
        self.assertIn("no answer within 0 s", logged.output[0])

    def test_without_the_live_figure_a_scan_too_small_is_still_refused_as_before(self) -> None:
        self.scanned(GIB)

        def room(record, node, vm_id):
            raise PveError("connection refused")

        with self.assertRaises(ApiError) as raised, self.assertLogs(restore_start.LOGGER, "WARNING"):
            self.start(room)

        self.assertEqual(raised.exception.code, "insufficient_datastore_space")
        self.assertEqual(TASKS, {})

    def test_a_taken_vm_name_is_answered_before_the_node_is_asked(self) -> None:
        RESOURCES_BY_HV["inv-pve"][("virtual_machine", "pve-01/120")] = {
            "resource_type": "virtual_machine",
            "external_id": "pve-01/120",
            "name": "app-01-restored",
            "payload": {},
        }

        def unreachable(record, node, vm_id):
            raise PveError("connection refused")

        with self.assertRaises(ApiError) as raised:
            self.start(unreachable)

        self.assertEqual(raised.exception.code, "target_vm_exists")

    def test_an_in_place_restore_asks_for_the_vm_so_the_node_it_runs_on_now_answers(self) -> None:
        result, asked = self.start(answer(lvm(10 * GIB), node="pve-02"), in_place=True)

        self.assertEqual(asked.call_args.args[1:], ("pve-01", "103"))
        self.assertEqual(TASKS[result["id"]]["parameters"]["restore_mode"], "in_place")
        self.assertEqual(TASKS[result["id"]]["parameters"]["repository_id"], self.repository["id"])

    def test_in_place_counts_the_room_the_vms_own_volumes_free_first(self) -> None:
        result, _ = self.start(answer(lvm(GIB // 2, own=4 * GIB), drives={"scsi0": "local-lvm"}), in_place=True)

        self.assertIn(result["id"], TASKS)

    def test_in_place_that_cannot_fit_even_after_the_vms_volumes_are_gone_is_refused(self) -> None:
        with self.assertRaises(ApiError) as raised:
            self.start(answer(lvm(GIB // 2, own=3 * GIB), node="pve-02", drives={"scsi0": "local-lvm"}), in_place=True)

        self.assertEqual(raised.exception.details["freed_bytes"], 3 * GIB)
        self.assertEqual(
            raised.exception.message,
            "Datastore 'local-lvm' on node pve-02 does not have enough free space for the disks that land on it: "
            "4.00 GiB required, 0.50 GiB free and 3.00 GiB that Proxmox VE frees when it removes the VM's own volumes "
            "there before it writes the restored ones",
        )

    def test_in_place_whose_vm_the_node_could_not_show_is_left_to_the_scan_figure(self) -> None:
        result, _ = self.start(answer(lvm(GIB // 2), drives={}), in_place=True)

        self.assertIn(result["id"], TASKS)

    def test_in_place_with_the_vms_thin_disk_grown_since_the_scan_still_starts(self) -> None:
        self.scanned(9 * GIB)

        result, _ = self.start(answer(lvm(GIB // 4, own=4 * GIB, kind="lvmthin"), drives={"scsi0": "local-lvm"}), in_place=True)

        self.assertIn(result["id"], TASKS)

    def test_in_place_measures_a_disk_moved_since_the_backup_where_it_is_now(self) -> None:
        room = {**lvm(10 * GIB), "other": {"free": GIB // 2, "type": "lvm", "own": GIB}}

        with self.assertRaises(ApiError) as raised:
            self.start(answer(room, drives={"scsi0": "other"}), in_place=True)

        self.assertIn("Datastore 'other' on node pve-01", raised.exception.message)

    def test_a_physical_disk_of_the_backup_takes_no_room_on_a_storage(self) -> None:
        manifest = json.loads(json.dumps(MANIFEST))
        manifest["disks"].append(
            {"disk_label": "scsi1", "datastore_path": "/dev/disk/by-id/ata-PHYS", "capacity_bytes": 100 * GIB, "store_mode": "full"}
        )
        Path(BACKUPS["rp-1"]["artifact"]["manifest_path"]).write_text(json.dumps(manifest), encoding="utf-8")
        self.scanned(200 * GIB)

        result, _ = self.start(answer(lvm(GIB // 2, own=4 * GIB), drives={"scsi0": "local-lvm"}), in_place=True)

        self.assertEqual(set(TASKS[result["id"]]["parameters"]["disk_room"]), {"scsi0"})


if __name__ == "__main__":
    unittest.main()


class PveTargetNameTests(PvePreflightCase):
    def test_a_name_a_vm_got_after_the_scan_is_refused_like_one_the_scan_saw(self) -> None:
        self.names.return_value = [{"vmid": "131", "node": "pve-02"}]

        with self.assertRaises(ApiError) as raised:
            self.start(answer(lvm(10 * GIB)))

        self.assertEqual((raised.exception.status_code, raised.exception.code), (409, "target_vm_exists"))
        self.assertEqual(raised.exception.message, "VM with target name already exists")
        self.assertEqual(raised.exception.details["vms"], [{"vmid": "131", "node": "pve-02"}])
        record, name = self.names.call_args.args
        self.assertEqual((record["id"], name), ("inv-pve", "app-01-restored"))
        self.assertEqual(TASKS, {})

    def test_a_free_name_starts_the_restore(self) -> None:
        result, _ = self.start(answer(lvm(10 * GIB)))

        self.assertEqual(TASKS[result["id"]]["parameters"]["target_vm_name"], "app-01-restored")
        self.names.assert_called_once()

    def test_a_cluster_that_cannot_be_asked_leaves_the_name_to_the_scan_and_the_session(self) -> None:
        for failure in (PveApiError("GET /nodes/pve-01/qemu: 595 no route to host"), PveError("no API address")):
            with self.subTest(failure=type(failure).__name__):
                self.names.side_effect = failure
                with self.assertLogs("python.srv.services.engine.restore_start", "WARNING") as logs:
                    result, _ = self.start(answer(lvm(10 * GIB)))
                self.assertIn(result["id"], TASKS)
                self.assertIn("The VM names of Proxmox VE inventory pve-lab could not be read", logs.output[0])
                TASKS.clear()

    def test_a_cluster_slower_than_the_budget_leaves_the_name_to_the_session(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        self.names.side_effect = lambda record, name: release.wait(5) and []
        with (
            patch.object(restore_start, "ROOM_READ_BUDGET_SECONDS", 0.05),
            self.assertLogs("python.srv.services.engine.restore_start", "WARNING") as logs,
        ):
            result, _ = self.start(answer(lvm(10 * GIB)))
        self.assertIn(result["id"], TASKS)
        self.assertIn("no answer within 0 s", logs.output[0])
        self.assertIn("it gave no answer to the VM names just before", logs.output[1])
        self.assertEqual(self.room_reads.call_count, 0)

    def test_a_cluster_that_refused_the_names_is_still_asked_for_its_room(self) -> None:
        self.names.side_effect = PveApiError("GET /cluster/status: 403 permission denied")
        with self.assertLogs("python.srv.services.engine.restore_start", "WARNING"), self.assertRaises(ApiError) as raised:
            self.start(answer(lvm(GIB // 2)))

        self.assertEqual(raised.exception.code, "insufficient_datastore_space")

    def test_an_in_place_restore_is_not_asked_about_its_own_name(self) -> None:
        self.start(answer(lvm(10 * GIB, own=0)), in_place=True)

        self.names.assert_not_called()

    def test_a_name_the_scan_saw_is_refused_without_asking_the_cluster(self) -> None:
        RESOURCES_BY_HV["inv-pve"][("virtual_machine", "131")] = {
            "resource_type": "virtual_machine",
            "external_id": "131",
            "name": "App-01-Restored",
            "payload": {},
        }

        with self.assertRaises(ApiError) as raised:
            self.start(answer(lvm(10 * GIB)))

        self.assertEqual(raised.exception.code, "target_vm_exists")
        self.names.assert_not_called()


class PveBridgeUseTests(PvePreflightCase):
    SDN_MESSAGE = (
        "Bridge internal is not in inventory pve-lab because AltaStor may not use it: its Proxmox VE user abr@pve "
        "has no SDN.Use on /sdn/zones/localnetwork/internal, so Proxmox VE does not list the bridge to it. Give "
        "abr@pve SDN.Use on /sdn/zones/localnetwork/internal in Proxmox VE and rescan the inventory, or map the "
        "adapter to another bridge"
    )

    def setUp(self) -> None:
        super().setUp()
        manifest = {**MANIFEST, "vm_config": {**MANIFEST["vm_config"], "network_adapters": [{"label": "net0", "network": "cloudlan"}]}}
        (self.folder / "rp-1.json").write_text(json.dumps(manifest), encoding="utf-8")
        RESOURCES_BY_HV["inv-pve"][("host", "pve-01")]["payload"]["networks"] = ["cloudlan"]
        refusal = patch(
            "python.srv.services.engine.restore_start.cluster_bridge_use_refused",
            return_value=("abr@pve", "/sdn/zones/localnetwork/internal"),
        )
        self.refusal = refusal.start()
        self.addCleanup(refusal.stop)
        room = patch("python.srv.services.engine.restore_start.storage_room", side_effect=answer(lvm(10 * GIB)))
        room.start()
        self.addCleanup(room.stop)

    def restore(self, **mapping):
        return restore_start.restore_start(
            {
                "restore_point_id": "rp-1",
                "target": {"inventory_id": "inv-pve", "host_id": "pve-01", "datastore_id": "local-lvm", "vm_name": "app-01-restored"},
                **mapping,
            }
        )

    def refused(self, **mapping) -> ApiError:
        with self.assertRaises(ApiError) as raised:
            self.restore(**mapping)
        return raised.exception

    def test_a_bridge_hidden_for_want_of_sdn_use_is_named_with_the_user_and_the_acl_path(self) -> None:
        manifest = json.loads((self.folder / "rp-1.json").read_text(encoding="utf-8"))
        nic = restore_start.restore_targets._build_restore_source_vm(BACKUPS["rp-1"], manifest)["nics"][0]["id"]
        mappings = (
            {"network_map": {"cloudlan": "internal"}},
            {"nic_network_map": {"net0": "internal"}},
            {"network_mappings": [{"source_nic_id": nic, "target_network_id": "inv-pve::network::internal"}]},
        )
        for mapping in mappings:
            with self.subTest(mapping=next(iter(mapping))):
                error = self.refused(**mapping)

                self.assertEqual((error.status_code, error.code), (404, "network_not_found"))
                self.assertEqual(error.message, self.SDN_MESSAGE)
                self.assertEqual(
                    {key: error.details[key] for key in ("network", "user", "acl_path", "missing_privilege")},
                    {
                        "network": "internal",
                        "user": "abr@pve",
                        "acl_path": "/sdn/zones/localnetwork/internal",
                        "missing_privilege": "SDN.Use",
                    },
                )
                record, bridge = self.refusal.call_args.args
                self.assertEqual((record["id"], bridge), ("inv-pve", "internal"))
                self.assertEqual(TASKS, {})

    def test_a_bridge_abr_may_use_but_the_cluster_lacks_keeps_the_not_found_answer(self) -> None:
        self.refusal.return_value = None

        error = self.refused(network_map={"cloudlan": "et-nosuch0"})

        self.assertEqual((error.status_code, error.code), (404, "network_not_found"))
        self.assertEqual(error.message, "Target network not found in inventory pve-lab: et-nosuch0")

    def test_a_cluster_that_cannot_tell_the_permissions_keeps_the_not_found_answer(self) -> None:
        self.refusal.side_effect = PveApiError("GET /access/permissions: 595 no route to host")

        with self.assertLogs("python.srv.services.engine.restore_start", "WARNING") as logs:
            error = self.refused(nic_network_map={"net0": "internal"})

        self.assertEqual(error.message, "Target network not found in inventory pve-lab: internal")
        self.assertIn("AltaStor's permissions on bridge internal of Proxmox VE inventory pve-lab could not be read", logs.output[0])

    def test_a_bridge_the_scan_saw_is_not_asked_about(self) -> None:
        result = self.restore(network_map={"cloudlan": "cloudlan"})

        self.assertIn(result["id"], TASKS)
        self.refusal.assert_not_called()

    def test_a_vsphere_inventory_is_never_asked_for_proxmox_permissions(self) -> None:
        HYPERVISORS["inv-vc"] = {"id": "inv-vc", "name": "vc-lab", "type": "vcenter", "kind": "vcenter"}

        self.assertIsNone(restore_start.proxmox_bridge_use_refused("inv-vc", "internal"))
        self.refusal.assert_not_called()

    def test_a_network_off_the_selected_node_keeps_its_own_answer(self) -> None:
        error = restore_start.ApiError(404, "network_not_found", "Target network is not available on the selected host", {"network": "internal"})

        self.assertIs(restore_start._hidden_bridge_refusal("inv-pve", error), error)
        self.refusal.assert_not_called()
