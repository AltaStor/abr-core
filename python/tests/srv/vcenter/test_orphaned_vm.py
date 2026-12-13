# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import types
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from unittest.mock import patch

from python.cli.commands import job_commands
from python.cli.commands.inventory_commands import InventoryCommands
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
)
from python.srv.plugins.vcenter.vcenter import VCenterNode, vm_state_problem
from python.srv.services.discovery import build_vcenter_resources
from python.srv.services.engine import (
    inventory_admin,
    inventory_records,
    inventory_tree,
    job_admin,
    job_create,
)
from python.srv.services.engine import inventory_admin as engine_inventory_admin
from python.srv.services.engine import job_create as engine_job_create
from python.tests.srv.vcenter.test_node import _fake_healthy_vm, _FakeServiceInstance


def _vm(vm_state: str, host_state: str = "connected") -> object:
    host = types.SimpleNamespace(name="esx-01.local", runtime=types.SimpleNamespace(connectionState=host_state))
    return types.SimpleNamespace(runtime=types.SimpleNamespace(connectionState=vm_state, host=host))


class VmStateProblemTests(unittest.TestCase):
    def test_each_state_that_cannot_be_read_is_named_with_what_to_do(self) -> None:
        cases = {
            "orphaned": "no ESXi host has it in its inventory, so its disks cannot be read. Re-register it in vCenter",
            "inaccessible": "its files on the datastore cannot be reached",
            "invalid": "vCenter cannot read its configuration",
        }
        for state, words in cases.items():
            with self.subTest(state=state):
                text = vm_state_problem("db-01", state)
                self.assertTrue(text.startswith(f"VM 'db-01' is {state} in vCenter: "))
                self.assertIn(words, text)
                self.assertIn("remove it from the job", text)

    def test_a_connected_or_unknown_vm_has_no_problem(self) -> None:
        for state in ("connected", "disconnected", "", None):
            with self.subTest(state=state):
                self.assertIsNone(vm_state_problem("db-01", state))


class BackupStartCheckTests(unittest.TestCase):
    def node(self, vm: object) -> VCenterNode:
        node = VCenterNode("vc.local", "administrator", "secret")
        node._get_vm = lambda vm_name: vm if vm_name == "db-01" else None  # type: ignore[method-assign]
        return node

    def test_an_orphaned_vm_is_refused_before_any_snapshot_work(self) -> None:
        with self.assertRaisesRegex(RuntimeError, r"^VM 'db-01' is orphaned in vCenter: no ESXi host has it"):
            self.node(_vm("orphaned")).ensure_vm_host_connected("db-01")

    def test_the_vm_state_is_named_before_its_host_state(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "is inaccessible in vCenter"):
            self.node(_vm("inaccessible", host_state="disconnected")).ensure_vm_host_connected("db-01")

    def test_a_disconnected_host_keeps_its_own_message(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "its ESXi host 'esx-01.local' is disconnected in vCenter"):
            self.node(_vm("disconnected", host_state="disconnected")).ensure_vm_host_connected("db-01")

    def test_a_connected_vm_on_a_connected_host_goes_on(self) -> None:
        self.node(_vm("connected")).ensure_vm_host_connected("db-01")


class _Context:
    def __init__(self, inventory: dict) -> None:
        self.inventory = inventory

    def __enter__(self) -> object:
        return types.SimpleNamespace(get_inventory=lambda: self.inventory, list_hosts=list)

    def __exit__(self, *exc_info: object) -> bool:
        return False


class DiscoveryTests(unittest.TestCase):
    def test_the_scan_keeps_each_vms_connection_state(self) -> None:
        orphaned = _fake_healthy_vm(name="db-01", uuid="uuid-db-01")
        orphaned.summary.runtime.connectionState = "orphaned"
        healthy = _fake_healthy_vm(name="web-01", uuid="uuid-web-01")
        healthy.summary.runtime.connectionState = "connected"
        older = _fake_healthy_vm(name="old-01", uuid="uuid-old-01")
        node = VCenterNode("vc.local", "administrator", "secret")
        node.si = _FakeServiceInstance([orphaned, healthy, older])

        inventory = node.get_inventory()

        states = {vm["name"]: vm["connection_state"] for vm in inventory["virtual_machines"]}
        self.assertEqual(states, {"db-01": "orphaned", "web-01": "connected", "old-01": None})
        hv = {
            "id": "inv-1",
            "name": "vc",
            "endpoint": "vc.local",
            "metadata": {"host": "vc.local", "credentials": {"username": "administrator", "password": "secret"}},
        }
        with patch("python.srv.plugins.vcenter.vcenter.VCenterNode", lambda *args, **kwargs: _Context(inventory)):
            resources = build_vcenter_resources(hv)
        payloads = {item["name"]: item["payload"] for item in resources if item["resource_type"] == "virtual_machine"}
        self.assertEqual(payloads["db-01"]["connection_state"], "orphaned")


def _resource(vm_id: str, name: str, state: str | None) -> dict:
    return {
        "resource_type": "virtual_machine",
        "external_id": vm_id,
        "name": name,
        "payload": {"host_name": "esx-01.local", "power_state": "poweredOff", "connection_state": state},
        "discovered_at": datetime.now(timezone.utc).isoformat(),
    }


class JobAndListTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        for patcher in (
            patch.object(inventory_admin, "assert_inventory_registrable", return_value={"identity": {}}),
            patch.object(inventory_admin, "AUTO_DISCOVER_ON_INVENTORY_ADD", False),
            patch.object(job_create, "_ensure_job_transport", lambda job: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Repo One", "type": "local", "path": "/tmp/repo-1"}
        self.inventory = engine_inventory_admin.create_inventory_record(
            {"name": "vc", "type": "vsphere", "address": "192.168.10.10", "username": "administrator", "password": "secret"}
        )
        RESOURCES_BY_HV[str(self.inventory["id"])] = {
            ("virtual_machine", "id-db-01"): _resource("id-db-01", "db-01", "orphaned"),
            ("virtual_machine", "id-web-01"): _resource("id-web-01", "web-01", "connected"),
            ("virtual_machine", "id-old-01"): _resource("id-old-01", "old-01", None),
        }

    def create(self, *vms: str) -> dict:
        return engine_job_create.create_backup_job(
            {
                "name": "Nightly",
                "vms": list(vms),
                "inventory_id": self.inventory["id"],
                "repo_id": "repo-1",
                "active_full_schedule": {"type": "weekly", "days": ["sunday"], "time": "02:00"},
            }
        )

    def test_job_create_warns_about_an_orphaned_vm_and_keeps_the_others(self) -> None:
        job = self.create("db-01", "web-01")

        self.assertEqual(job["vm_names"], ["db-01", "web-01"])
        self.assertEqual(len(job["warnings"]), 1)
        self.assertTrue(job["warnings"][0].startswith("VM 'db-01' is orphaned in vCenter: no ESXi host has it"))
        self.assertTrue(job["warnings"][0].endswith("Until then its backups fail"))
        self.assertNotIn("warnings", JOBS[job["id"]])

    def test_job_create_of_connected_vms_says_nothing(self) -> None:
        self.assertNotIn("warnings", self.create("web-01", "old-01"))

    def test_job_edit_warns_when_the_vms_it_is_given_include_an_orphan(self) -> None:
        job = self.create("web-01")

        edited = job_admin.edit_job_record(job["id"], {"vms": ["web-01", "db-01"]})
        renamed = job_admin.edit_job_record(job["id"], {"description": "nightly backups"})

        self.assertEqual(len(edited["warnings"]), 1)
        self.assertIn("'db-01' is orphaned", edited["warnings"][0])
        self.assertNotIn("warnings", renamed)

    def test_the_vm_tree_carries_the_state(self) -> None:
        with patch.object(inventory_records, "list_inventory_records", return_value=[{**self.inventory, "status": "available"}]):
            tree = inventory_tree.list_inventory_vm_tree()

        states = {node["label"]: node["connection_state"] for node in InventoryCommands._collect_vm_nodes(tree[0])}
        self.assertEqual(states, {"db-01": "orphaned", "web-01": "connected", "old-01": None})


class CliWarningTests(unittest.TestCase):
    def test_warnings_go_to_stderr(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            job_commands._print_job_warnings({"warnings": ["VM 'db-01' is orphaned in vCenter"]})
            job_commands._print_job_warnings({"id": "job-1"})
            job_commands._print_job_warnings(None)

        self.assertEqual(stderr.getvalue(), "Warning: VM 'db-01' is orphaned in vCenter\n")


if __name__ == "__main__":
    unittest.main()
