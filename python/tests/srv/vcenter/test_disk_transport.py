# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import struct
import tempfile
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
    SYSTEM_STATE,
    TASKS,
)
from python.srv.plugins.vcenter import disk_transport

REAL_TRANSPORT_PROBLEM = disk_transport.transport_problem
from python.srv.plugins.vcenter.vcenter_backup import (
    VCenterBackupError,
    _build_vddk_args,
)
from python.srv.plugins.vcenter.vcenter_restore import _build_abr_restore_command
from python.srv.services import vsphere_access
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    inventory_admin,
    inventory_records,
    job_admin,
    job_create,
    job_records,
    job_start,
    job_views,
    session_records,
)
from python.srv.services.engine import inventory_admin as engine_inventory_admin


def _launcher(root: Path, *, with_vddk: bool, takes_library_file: bool = False) -> Path:
    tool = root / "tools" / "abr-vmdk-tool" / "abr-vmdk-tool.sh"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\n" + (': "${ABR_VMDK_TOOL_VDDK_LIB:-}"\n' if takes_library_file else ""))
    if with_vddk:
        library = root / "tools" / "vddk" / "lib64" / "libvixDiskLib.so"
        library.parent.mkdir(parents=True)
        library.write_text("")
    return tool


class TransportChoiceTests(unittest.TestCase):
    def test_values_are_read_case_blind_and_inventory_means_none(self) -> None:
        self.assertEqual(disk_transport.parse_transport(" SOAP "), "soap")
        self.assertIsNone(disk_transport.parse_transport(""))
        self.assertIsNone(disk_transport.parse_transport("inventory", inventory_allowed=True))
        for value, allowed in (("nbd", False), ("inventory", False), ("hotadd", True)):
            with self.subTest(value=value), self.assertRaises(ValueError):
                disk_transport.parse_transport(value, inventory_allowed=allowed)

    def test_a_session_takes_the_job_override_else_the_inventory_else_vddk(self) -> None:
        soap_inventory = {"metadata": {"vsphere_transport": "soap"}}
        self.assertEqual(disk_transport.session_transport({"task_parameters": {"vsphere_transport": "vddk"}}, soap_inventory), "vddk")
        self.assertEqual(disk_transport.session_transport({"task_parameters": {}}, soap_inventory), "soap")
        self.assertEqual(disk_transport.session_transport(None, {"metadata": {}}), "vddk")
        self.assertEqual(disk_transport.session_transport(None, {"metadata": {"vsphere_transport": "bogus"}}), "vddk")


class TransportAvailabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("ABR_VMDK_TOOL_VDDK_DIR", None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_the_vddk_is_found_next_to_the_tool_like_the_launcher_finds_it(self) -> None:
        tool = _launcher(self.root, with_vddk=True)
        self.assertEqual(disk_transport.vddk_library(tool), self.root / "tools" / "vddk" / "lib64" / "libvixDiskLib.so")
        self.assertIsNone(disk_transport.transport_problem("vddk", tool))

    def test_a_missing_vddk_is_named_with_the_way_out(self) -> None:
        tool = _launcher(self.root, with_vddk=False)
        problem = disk_transport.transport_problem("vddk", tool)
        self.assertIn("the VMware VDDK is not installed", problem)
        self.assertIn("use the vSphere SOAP transport", problem)

    def test_a_configured_vddk_folder_without_the_vddk_stops_both_transports_and_says_so(self) -> None:
        tool = _launcher(self.root, with_vddk=True)
        os.environ["ABR_VMDK_TOOL_VDDK_DIR"] = str(self.root / "elsewhere")
        for transport in ("vddk", "soap"):
            with self.subTest(transport=transport), patch.object(disk_transport, "disk_tool_has_soap_api", return_value=True):
                problem = disk_transport.transport_problem(transport, tool)
                self.assertIn("ABR_VMDK_TOOL_VDDK_DIR is set to", problem)
                self.assertIn("neither transport works", problem)

    def test_a_configured_vddk_folder_with_the_vddk_is_used(self) -> None:
        tool = _launcher(self.root, with_vddk=False)
        library = self.root / "custom" / "lib64" / "libvixDiskLib.so"
        library.parent.mkdir(parents=True)
        library.write_text("")
        os.environ["ABR_VMDK_TOOL_VDDK_DIR"] = str(self.root / "custom")
        self.assertIsNone(disk_transport.transport_problem("vddk", tool))

    def test_soap_needs_a_tool_that_knows_it(self) -> None:
        tool = _launcher(self.root, with_vddk=True)
        with patch.object(disk_transport, "disk_tool_has_soap_api", return_value=False):
            self.assertIn("has no --api soap", disk_transport.transport_problem("soap", tool))
        with patch.object(disk_transport, "disk_tool_has_soap_api", return_value=True):
            self.assertIsNone(disk_transport.transport_problem("soap", tool))

    def test_a_tool_that_is_not_the_launcher_is_not_judged(self) -> None:
        other = self.root / "custom-tool"
        other.write_text("")
        self.assertIsNone(disk_transport.transport_problem("vddk", other))


class ToolArgumentTests(unittest.TestCase):
    def _args(self, **overrides) -> list[str]:
        options = {
            "vmdk_path": "[ds] vm/vm.vmdk",
            "host": "vc.local",
            "port": 443,
            "username": "user",
            "password": "placeholder",
            "thumbprint": "AA:BB",
            "vm_spec": "moref=vm-1",
            "transport_mode": "nbdssl",
        }
        options.update(overrides)
        return _build_vddk_args(**options)

    def test_vddk_commands_stay_as_they_were(self) -> None:
        args = self._args()
        self.assertEqual(args[-2:], ["--transport", "nbdssl"])
        self.assertNotIn("--api", args)
        self.assertEqual(self._args(api="vddk"), args)

    def test_soap_asks_for_the_soap_api_and_drops_the_vddk_transport(self) -> None:
        args = self._args(api="soap")
        self.assertEqual(args[-2:], ["--api", "soap"])
        self.assertNotIn("--transport", args)

    def test_only_soap_may_leave_out_the_vm(self) -> None:
        self.assertNotIn("--vm", self._args(api="soap", vm_spec=None))
        with self.assertRaises(VCenterBackupError):
            self._args(vm_spec=None)

    def test_a_soap_restore_names_the_cluster_of_its_temporary_vm(self) -> None:
        common = {
            "tool_path": Path("/opt/tool"),
            "repository": {"type": "local"},
            "abr_path": "/srv/repo/vm",
            "backup_name": "disk-1",
            "remote_datastore_path": "[ds] vm/01-disk.vmdk",
            "host": "vc.local",
            "port": 443,
            "username": "user",
            "password": "placeholder",
            "thumbprint": "AA:BB",
            "vm_moref": "moref=vm-1",
            "transport_mode": "nbdssl",
        }
        soap = _build_abr_restore_command(**common, api="soap", cluster="Cluster-A")
        self.assertEqual(soap[-4:], ["--api", "soap", "--cluster", "Cluster-A"])
        vddk = _build_abr_restore_command(**common, cluster="Cluster-A")
        self.assertNotIn("--cluster", vddk)
        self.assertEqual(vddk[-2:], ["--transport", "nbdssl"])


class _Catalog(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, SYSTEM_STATE, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        registrable = patch.object(inventory_admin, "assert_inventory_registrable", return_value={})
        registrable.start()
        self.addCleanup(registrable.stop)
        available = patch.object(disk_transport, "transport_problem", return_value=None)
        self.problem = available.start()
        self.addCleanup(available.stop)

    def _refused(self, call, *args, **kwargs) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call(*args, **kwargs)
        return caught.exception

    def _vsphere(self, name: str = "vc", **extra) -> dict:
        return engine_inventory_admin.create_inventory_record(
            {"name": name, "type": "vsphere", "address": f"{name}.local", "username": "user", "password": "placeholder", **extra}
        )


class InventoryTransportTests(_Catalog):
    def test_a_new_vsphere_inventory_uses_vddk_unless_told_otherwise(self) -> None:
        self.assertEqual(self._vsphere()["transport"], "vddk")
        soap = self._vsphere("vc2", transport="soap")
        self.assertEqual(soap["transport"], "soap")
        self.assertEqual(HYPERVISORS[soap["id"]]["metadata"]["vsphere_transport"], "soap")

    def test_an_unknown_transport_or_one_on_hyper_v_is_refused(self) -> None:
        self.assertIn("transport must be one of: vddk, soap", self._refused(self._vsphere, transport="nbd").message)
        hyperv = {"name": "hv", "type": "hyper-v", "address": "hv.local", "username": "user", "password": "placeholder", "transport": "soap"}
        self.assertIn("vSphere inventories", self._refused(engine_inventory_admin.create_inventory_record, hyperv).message)

    def test_a_transport_this_server_cannot_use_is_refused_with_its_reason(self) -> None:
        self.problem.return_value = "The VDDK transport is not available: the VMware VDDK is not installed"
        error = self._refused(self._vsphere, transport="vddk")
        self.assertEqual((error.status_code, error.code), (503, "transport_unavailable"))
        self.assertIn("VDDK is not installed", error.message)

    def test_edit_switches_the_transport(self) -> None:
        inventory = self._vsphere()
        with patch.object(inventory_admin, "_recheck_inventory_connection", side_effect=AssertionError("no reconnect for a transport")):
            edited = engine_inventory_admin.edit_inventory_record(inventory["id"], {"transport": "soap"})
        self.assertEqual(edited["transport"], "soap")

    def test_the_first_start_hands_the_old_vddk_default_back_to_the_server_wide_one(self) -> None:
        vddk = self._vsphere()
        soap = self._vsphere("vc2", transport="soap")
        HYPERVISORS[vddk["id"]]["metadata"]["vsphere_transport"] = "vddk"
        HYPERVISORS["hv"] = {"id": "hv", "name": "hv", "type": "hyper-v", "metadata": {}}
        with patch.object(vsphere_access, "persist_hypervisor", side_effect=lambda record: HYPERVISORS.__setitem__(record["id"], record)), \
                patch.object(disk_transport, "librevddk_library", return_value=Path("/nonexistent/librevddk/lib64/libvixDiskLib.so")):
            self.assertEqual(vsphere_access.initialise(), 1)
            self.assertEqual(vsphere_access.initialise(), 0)
        self.assertEqual(disk_transport.global_settings()["api"], "vddk")
        self.assertIsNone(disk_transport.global_settings()["vddk_library"])
        self.assertNotIn("vsphere_transport", HYPERVISORS[vddk["id"]]["metadata"])
        self.assertEqual(HYPERVISORS[soap["id"]]["metadata"]["vsphere_transport"], "soap")
        self.assertEqual(inventory_records.resolve_inventory(record_id=vddk["id"])["transport"], "vddk")

    def test_inherit_hands_the_transport_back_to_the_server_wide_one(self) -> None:
        inventory = self._vsphere(api="soap")
        self.assertEqual((inventory["api"], inventory["effective_api"], inventory["api_source"]), ("soap", "soap", "hypervisor"))
        edited = engine_inventory_admin.edit_inventory_record(inventory["id"], {"api": "inherit"})
        self.assertEqual(
            (edited["transport"], edited["api"], edited["effective_api"], edited["api_source"]), ("vddk", "inherit", "vddk", "global")
        )
        self.assertNotIn("vsphere_transport", HYPERVISORS[inventory["id"]]["metadata"])

    def test_api_and_its_earlier_name_transport_must_agree(self) -> None:
        self.assertEqual(self._vsphere(api="soap", transport="soap")["api"], "soap")
        error = self._refused(self._vsphere, "vc2", api="soap", transport="vddk")
        self.assertIn("api and transport name the same setting", error.message)


class JobTransportTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Repo One", "type": "local", "path": "/tmp/repo-1", "metadata": {}}
        self.inventory = self._vsphere()
        RESOURCES_BY_HV[str(self.inventory["id"])] = {
            ("virtual_machine", "id-web"): {
                "resource_type": "virtual_machine",
                "external_id": "id-web",
                "name": "web",
                "payload": {},
                "discovered_at": datetime.now(timezone.utc).isoformat(),
            }
        }

    def _job(self, **task_parameters) -> dict:
        return job_create.create_backup_job(
            {
                "name": f"job-{len(JOBS)}",
                "vms": ["web"],
                "inventory_id": self.inventory["id"],
                "repo_id": "repo-1",
                "active_full_schedule": {"type": "weekly", "days": ["sunday"], "time": "02:00"},
                "task_parameters": task_parameters,
            }
        )

    def test_a_job_uses_its_inventory_until_it_overrides_it(self) -> None:
        plain = self._job()
        self.assertEqual((plain["transport"], plain["effective_transport"]), ("inventory", "vddk"))
        soap = self._job(vsphere_transport="soap")
        self.assertEqual((soap["transport"], soap["effective_transport"]), ("soap", "soap"))
        engine_inventory_admin.edit_inventory_record(self.inventory["id"], {"transport": "soap"})
        self.assertEqual(job_views.job_to_dto(JOBS[plain["id"]])["effective_transport"], "soap")

    def test_inventory_clears_the_override(self) -> None:
        job = self._job(vsphere_transport="soap")
        edited = job_admin.edit_job_record(job["id"], {"task_parameters": {"vsphere_transport": "inventory"}})
        self.assertEqual(edited["transport"], "inventory")
        self.assertNotIn("vsphere_transport", JOBS[job["id"]]["task_parameters"])

    def test_an_unknown_override_is_refused(self) -> None:
        self.assertIn("vsphere_transport must be one of", self._refused(self._job, vsphere_transport="hotadd").message)

    def test_a_session_keeps_the_transport_it_was_created_with(self) -> None:
        job = JOBS[self._job()["id"]]
        session = job_start._create_backup_session(job, vm_id=job["vm_ids"][0], vm_name="web", execution_type="ActiveFull", execution_reason="Manual", run_id="run-1")
        self.assertEqual(TASKS[session["id"]]["parameters"]["vsphere_transport"], "vddk")
        engine_inventory_admin.edit_inventory_record(self.inventory["id"], {"transport": "soap"})
        self.assertEqual(TASKS[session["id"]]["parameters"]["vsphere_transport"], "vddk")
        later = job_start._create_backup_session(job, vm_id=job["vm_ids"][0], vm_name="web", execution_type="ActiveFull", execution_reason="Manual", run_id="run-2")
        self.assertEqual(TASKS[later["id"]]["parameters"]["vsphere_transport"], "soap")


class SessionViewTests(unittest.TestCase):
    def test_session_details_name_the_transport_of_vsphere_sessions_only(self) -> None:
        soap = {"id": "t1", "task_type": "restore", "status": "completed", "parameters": {"vsphere_transport": "soap"}, "result": {}}
        hyperv = {"id": "t2", "task_type": "backup", "status": "completed", "parameters": {}, "result": {}}
        self.assertEqual(session_records.session_to_dto(soap)["transport"], "soap")
        self.assertNotIn("transport", session_records.session_to_dto(hyperv))


def _shared_library(path: Path, symbols: dict[str, bool]) -> Path:
    """A minimal ELF64 file with a dynamic symbol table: name -> defined (True) or only imported (False)."""
    names = b"\0" + b"".join(name.encode() + b"\0" for name in symbols)
    table = bytes(24)
    offset = 1
    for name, defined in symbols.items():
        table += struct.pack("<IBBHQQ", offset, 0x12, 0, 7 if defined else 0, 0, 0)
        offset += len(name) + 1
    sections_at = 64 + len(names) + len(table)
    header = b"\x7fELF" + bytes([2, 1, 1]) + bytes(9)
    header += struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 0, sections_at, 0, 64, 0, 0, 64, 3, 0)
    sections = bytes(64)
    sections += struct.pack("<IIQQQQIIQQ", 0, 3, 0, 0, 64, len(names), 0, 0, 1, 0)
    sections += struct.pack("<IIQQQQIIQQ", 0, 11, 0, 0, 64 + len(names), len(table), 1, 1, 8, 24)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + names + table + sections)
    return path


class LibraryFileTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_a_vddk_library_is_one_that_defines_vixdisklib_initex(self) -> None:
        vddk = _shared_library(self.root / "libvixDiskLib.so.9.1.0.0", {"VixDiskLib_Open": True, "VixDiskLib_InitEx": True})
        user = _shared_library(self.root / "libvixMntapi.so", {"VixDiskLib_InitEx": False})
        self.assertIsNone(disk_transport.library_problem(str(vddk)))
        self.assertIn("does not export 'VixDiskLib_InitEx'", disk_transport.library_problem(str(user)))
        text = self.root / "notes.txt"
        text.write_text("not a library")
        self.assertIn("is not a shared library", disk_transport.library_problem(str(text)))

    def test_a_library_must_be_a_full_path_to_a_file_that_is_there(self) -> None:
        self.assertIn("full path", disk_transport.library_problem("lib64/libvixDiskLib.so"))
        self.assertIn("There is no file", disk_transport.library_problem(str(self.root / "missing.so")))
        self.assertIn("is not a file", disk_transport.library_problem(str(self.root)))

    def test_the_resolved_file_name_follows_the_links(self) -> None:
        real = _shared_library(self.root / "libvixDiskLib.so.9.1.0.0", {"VixDiskLib_InitEx": True})
        (self.root / "libvixDiskLib.so").symlink_to(real.name)
        self.assertEqual(disk_transport.resolved_file_name(self.root / "libvixDiskLib.so"), "libvixDiskLib.so.9.1.0.0")
        self.assertIsNone(disk_transport.resolved_file_name(self.root / "missing.so"))


class AccessResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("ABR_VMDK_TOOL_VDDK_DIR", None)
        SYSTEM_STATE.clear()
        self.addCleanup(SYSTEM_STATE.clear)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.tool = _launcher(self.root, with_vddk=True, takes_library_file=True)
        located = patch.object(disk_transport, "default_disk_tool_path", return_value=self.tool)
        located.start()
        self.addCleanup(located.stop)
        self.directory = self.root / "tools" / "vddk"
        self.default = str(self.directory / "lib64" / "libvixDiskLib.so")
        self.own = str(_shared_library(self.root / "own" / "libvixDiskLib.so.9.1.0.0", {"VixDiskLib_InitEx": True}))
        self.server = str(_shared_library(self.root / "ovddk" / "libvixDiskLib.so.8.0.3", {"VixDiskLib_InitEx": True}))

    def _inventory(self, **metadata) -> dict:
        return {"id": "vc", "type": "vsphere", "metadata": metadata}

    def _library(self, inventory: dict) -> tuple[str, str]:
        access = disk_transport.resolve_access(inventory)
        return access["vddk_library"], access["vddk_library_source"]

    def test_nothing_set_falls_back_to_the_vddk_directory(self) -> None:
        self.assertEqual(self._library(self._inventory()), (self.default, "vddk_directory"))
        self.assertEqual(disk_transport.resolve_access(self._inventory())["api_source"], "global")

    def test_the_server_wide_library_applies_to_inventories_without_their_own(self) -> None:
        disk_transport.store_global_settings("vddk", self.server, updated_by="admin")
        self.assertEqual(self._library(self._inventory()), (self.server, "global"))

    def test_the_inventory_library_wins_over_the_server_wide_one(self) -> None:
        own = self._inventory(vddk_library=self.own)
        self.assertEqual(self._library(own), (self.own, "hypervisor"))
        disk_transport.store_global_settings("vddk", self.server, updated_by="admin")
        self.assertEqual(self._library(own), (self.own, "hypervisor"))

    def test_the_transport_comes_from_the_job_then_the_inventory_then_the_server(self) -> None:
        disk_transport.store_global_settings("soap", None, updated_by="admin")
        inventory = self._inventory()
        self.assertEqual(disk_transport.resolve_access(inventory)["api"], "soap")
        inventory["metadata"]["vsphere_transport"] = "vddk"
        self.assertEqual(disk_transport.resolve_access(inventory)["api_source"], "hypervisor")
        job = {"task_parameters": {"vsphere_transport": "soap"}}
        self.assertEqual(
            {key: disk_transport.resolve_access(inventory, job)[key] for key in ("api", "api_source")},
            {"api": "soap", "api_source": "job"},
        )

    def test_a_library_passes_only_the_library_variable_whatever_the_service_has(self) -> None:
        parameters = disk_transport.session_parameters(self._inventory(vddk_library=self.own))
        service = {"ABR_VMDK_TOOL_VDDK_DIR": "/opt/vddk", "ABR_VMDK_TOOL_VDDK_LIB": "/old.so", "PATH": "/usr/bin"}
        environment = disk_transport.tool_environment(parameters, base=service)
        self.assertEqual(environment["ABR_VMDK_TOOL_VDDK_LIB"], self.own)
        self.assertNotIn("ABR_VMDK_TOOL_VDDK_DIR", environment)
        self.assertEqual(environment["PATH"], "/usr/bin")
        self.assertEqual(parameters["vddk_library_file"], "libvixDiskLib.so.9.1.0.0")

    def test_the_default_library_passes_only_the_directory(self) -> None:
        service = {"ABR_VMDK_TOOL_VDDK_LIB": "/old.so"}
        for inventory in (self._inventory(), self._inventory(vddk_library=self.default)):
            with self.subTest(inventory=inventory):
                environment = disk_transport.tool_environment(disk_transport.session_parameters(inventory), base=service)
                self.assertEqual(environment, {"ABR_VMDK_TOOL_VDDK_DIR": str(self.directory)})

    def test_soap_passes_neither_and_a_session_from_before_keeps_the_service_environment(self) -> None:
        parameters = disk_transport.session_parameters(self._inventory(vsphere_transport="soap", vddk_library=self.own))
        self.assertEqual(parameters, {"vsphere_transport": "soap", "vsphere_api_source": "hypervisor"})
        service = {"ABR_VMDK_TOOL_VDDK_DIR": "/opt/vddk", "ABR_VMDK_TOOL_VDDK_LIB": "/old.so"}
        self.assertEqual(disk_transport.tool_environment(parameters, base=service), {})
        self.assertIsNone(disk_transport.tool_environment({"vsphere_transport": "vddk"}, base=service))

    def test_the_inventory_view_names_a_library_that_is_gone(self) -> None:
        own = self._inventory(vddk_library=self.own)
        self.assertIsNone(disk_transport.inventory_view(own)["vddk_library_problem"])

        Path(self.own).unlink()
        view = disk_transport.inventory_view(own)

        self.assertEqual(view["effective_vddk_library"], self.own)
        self.assertIn(f"There is no file {self.own} on the backup server", view["vddk_library_problem"])

    def test_the_inventory_view_of_the_default_or_server_wide_library_has_no_problem_while_it_is_there(self) -> None:
        self.assertIsNone(disk_transport.inventory_view(self._inventory())["vddk_library_problem"])
        disk_transport.store_global_settings("vddk", self.server, updated_by="admin")
        self.assertIsNone(disk_transport.inventory_view(self._inventory())["vddk_library_problem"])

        Path(self.server).unlink()

        self.assertIn("There is no file", disk_transport.inventory_view(self._inventory())["vddk_library_problem"])

    def test_the_server_wide_settings_name_the_problem_on_the_inventory_entry(self) -> None:
        from python.srv.services import vsphere_access

        record = {"id": "vc", "name": "vc", "type": "vsphere", "metadata": {"vddk_library": self.own}}
        other = {"id": "vc2", "name": "vc2", "type": "vsphere", "metadata": {}}
        Path(self.own).unlink()
        with patch.object(vsphere_access, "_vsphere_inventories", return_value=[record, other]):
            entries = {entry["name"]: entry for entry in vsphere_access.settings_dto()["hypervisors"]}

        self.assertIn("There is no file", entries["vc"]["vddk_library_problem"])
        self.assertIsNone(entries["vc2"]["vddk_library_problem"])

    def test_a_library_the_launcher_does_not_know_is_refused(self) -> None:
        old = _launcher(self.root / "old", with_vddk=True)
        problem = disk_transport.transport_problem("vddk", old, library=self.own)
        self.assertIn("does not take a VDDK library file", problem)
        self.assertIsNone(disk_transport.transport_problem("vddk", self.tool, library=self.own))
        self.assertIn("There is no file", disk_transport.transport_problem("vddk", self.tool, library="/gone/lib.so"))


class ServerWideSettingsTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self.problem.stop()
        environment = patch.dict(os.environ, {}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("ABR_VMDK_TOOL_VDDK_DIR", None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        located = patch.object(disk_transport, "default_disk_tool_path", return_value=_launcher(self.root, with_vddk=True, takes_library_file=True))
        located.start()
        self.addCleanup(located.stop)
        soap = patch.object(disk_transport, "disk_tool_has_soap_api", return_value=True)
        soap.start()
        self.addCleanup(soap.stop)
        self.library = str(_shared_library(self.root / "ovddk" / "libvixDiskLib.so", {"VixDiskLib_InitEx": True}))

    def test_without_the_flag_inventories_keep_their_own_values(self) -> None:
        own = self._vsphere(transport="soap")
        plain = self._vsphere("vc2")
        settings, changed, updated = vsphere_access.update_settings({"vddk_library": self.library}, updated_by="admin")
        self.assertEqual((changed, updated), (["vddk_library"], []))
        self.assertEqual((settings["vddk_library"], settings["vddk_library_source"]), (self.library, "global"))
        self.assertEqual(inventory_records.resolve_inventory(record_id=own["id"])["transport"], "soap")
        self.assertEqual(inventory_records.resolve_inventory(record_id=plain["id"])["effective_vddk_library"], self.library)

    def test_the_flag_hands_every_inventory_back_and_names_them(self) -> None:
        own = self._vsphere(transport="soap")
        self._vsphere("vc2")
        _settings, _changed, updated = vsphere_access.update_settings(
            {"api": "vddk", "apply_to_existing_hypervisors": True}, updated_by="admin"
        )
        self.assertEqual(updated, [{"id": own["id"], "name": "vc"}])
        self.assertEqual(inventory_records.resolve_inventory(record_id=own["id"])["api_source"], "global")

    def test_the_directory_default_or_null_resets_the_library(self) -> None:
        vsphere_access.update_settings({"vddk_library": self.library}, updated_by="admin")
        settings, _changed, _updated = vsphere_access.update_settings({"vddk_library": None}, updated_by="admin")
        self.assertIsNone(settings["vddk_library"])
        settings, changed, _updated = vsphere_access.update_settings({"vddk_library": settings["default_vddk_library"]}, updated_by="admin")
        self.assertEqual((settings["vddk_library"], changed), (None, []))

    def test_a_file_that_is_not_a_vddk_is_refused_next_to_the_field(self) -> None:
        other = str(_shared_library(self.root / "libcrypto.so.3", {"EVP_sha256": True}))
        for call in (
            lambda: vsphere_access.update_settings({"vddk_library": other}, updated_by="admin"),
            lambda: self._vsphere(vddk_library=other),
        ):
            error = self._refused(call)
            self.assertEqual((error.status_code, error.code), (422, "invalid_vddk_library"))
            self.assertIn("does not export 'VixDiskLib_InitEx'", error.details["fields"]["vddk_library"])

    def test_an_inventory_library_needs_the_vddk(self) -> None:
        error = self._refused(self._vsphere, transport="soap", vddk_library=self.library)
        self.assertEqual(error.code, "invalid_vddk_library")
        inventory = self._vsphere(vddk_library=self.library)
        self.assertEqual((inventory["vddk_library"], inventory["vddk_library_source"]), (self.library, "hypervisor"))
        cleared = engine_inventory_admin.edit_inventory_record(inventory["id"], {"vddk_library": "inherit"})
        self.assertEqual((cleared["vddk_library"], cleared["vddk_library_source"]), (None, "vddk_directory"))

    def test_librevddk_takes_the_librevddk_library_of_the_server_for_an_inventory_and_server_wide(self) -> None:
        with patch.object(disk_transport, "librevddk_library", return_value=Path(self.library)):
            created = self._vsphere(vddk_library="librevddk")
            plain = self._vsphere("vc2")
            edited = engine_inventory_admin.edit_inventory_record(plain["id"], {"vddk_library": "LibreVDDK"})
            settings, changed, _updated = vsphere_access.update_settings({"vddk_library": "librevddk"}, updated_by="admin")

        self.assertEqual((created["vddk_library"], created["vddk_library_source"]), (self.library, "hypervisor"))
        self.assertEqual((edited["vddk_library"], edited["vddk_library_source"]), (self.library, "hypervisor"))
        self.assertEqual((settings["vddk_library"], changed), (self.library, ["vddk_library"]))

    def test_the_old_word_ovddk_is_refused_as_a_relative_path(self) -> None:
        with patch.object(disk_transport, "librevddk_library", return_value=Path(self.library)):
            error = self._refused(self._vsphere, vddk_library="ovddk")

        self.assertEqual((error.status_code, error.code), (422, "invalid_vddk_library"))
        self.assertIn("or librevddk for the LibreVDDK library", error.message)

    def test_librevddk_without_librevddk_installed_is_refused_and_changes_nothing(self) -> None:
        inventory = self._vsphere()
        with patch.object(disk_transport, "librevddk_library", return_value=self.root / "missing" / "libvixDiskLib.so"):
            error = self._refused(lambda: engine_inventory_admin.edit_inventory_record(inventory["id"], {"vddk_library": "librevddk"}))

        self.assertEqual((error.status_code, error.code), (422, "invalid_vddk_library"))
        self.assertIn("LibreVDDK is not installed on the backup server", error.details["fields"]["vddk_library"])
        self.assertIsNone(inventory_records.resolve_inventory(record_id=inventory["id"])["vddk_library"])

    def test_a_relative_library_is_refused_with_both_forms_named(self) -> None:
        error = self._refused(self._vsphere, vddk_library="lib64/libvixDiskLib.so")

        self.assertIn("full path that starts with /, or librevddk for the LibreVDDK library", error.message)

    def test_a_session_records_and_shows_what_it_uses(self) -> None:
        inventory = self._vsphere(vddk_library=self.library)
        parameters = job_records.session_transport_parameters(HYPERVISORS[inventory["id"]])
        dto = session_records.session_to_dto({"id": "t1", "task_type": "backup", "status": "running", "parameters": parameters, "result": {}})
        self.assertEqual(
            {key: dto[key] for key in ("transport", "api_source", "vddk_library", "vddk_library_file", "vddk_library_source")},
            {
                "transport": "vddk",
                "api_source": "global",
                "vddk_library": self.library,
                "vddk_library_file": "libvixDiskLib.so",
                "vddk_library_source": "hypervisor",
            },
        )
        self.assertEqual(
            disk_transport.describe_access(parameters, verb="read"),
            f"Disks are read over VDDK (the server-wide default), with the VDDK library {self.library} (set for the hypervisor)",
        )


if __name__ == "__main__":
    unittest.main()


class StartingSettingsTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self.problem.stop()
        environment = patch.dict(os.environ, {"ABR_VSPHERE_API": "vddk", "ABR_VSPHERE_VDDK_LIB": "librevddk"}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("ABR_VMDK_TOOL_VDDK_DIR", None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.launcher = _launcher(self.root, with_vddk=False, takes_library_file=True)
        located = patch.object(disk_transport, "default_disk_tool_path", return_value=self.launcher)
        located.start()
        self.addCleanup(located.stop)
        soap = patch.object(disk_transport, "disk_tool_has_soap_api", return_value=True)
        soap.start()
        self.addCleanup(soap.stop)
        system = patch.object(disk_transport, "SYSTEM_LIBRARY_DIRS", ())
        system.start()
        self.addCleanup(system.stop)
        self.ovddk = self.root / "tools" / "ovddk" / "lib64" / "libvixDiskLib.so"
        self.libre = self.root / "tools" / "librevddk" / "lib64" / "libvixDiskLib.so"
        self.vmware = self.root / "tools" / "vddk" / "lib64" / "libvixDiskLib.so"

    def _library(self, path: Path, *, exports: bool = True) -> str:
        return str(_shared_library(path, {"VixDiskLib_InitEx": exports}))

    def _start(self) -> tuple[dict, list[str]]:
        with self.assertLogs(vsphere_access.logger, level="INFO") as logs:
            vsphere_access.initialise()
        return disk_transport.global_settings(), logs.output

    def test_a_fresh_install_starts_with_librevddk_when_it_is_installed(self) -> None:
        self._library(self.libre)

        settings, _logs = self._start()

        self.assertEqual((settings["api"], settings["vddk_library"]), ("vddk", str(self.libre)))
        dto = vsphere_access.settings_dto()
        self.assertEqual(dto["vddk_library_source"], "global")
        self.assertNotIn("confirmed", dto)

    def test_without_librevddk_a_fresh_install_follows_the_vddk_directory_and_says_why(self) -> None:
        settings, logs = self._start()

        self.assertEqual((settings["api"], settings["vddk_library"]), ("vddk", None))
        self.assertTrue(any("LibreVDDK is not installed" in line for line in logs), logs)

    def test_server_conf_values_are_taken_on_a_fresh_install(self) -> None:
        library = self._library(self.root / "custom" / "lib64" / "libvixDiskLib.so.9")
        os.environ.update({"ABR_VSPHERE_API": "soap", "ABR_VSPHERE_VDDK_LIB": library})

        settings, _logs = self._start()

        self.assertEqual((settings["api"], settings["vddk_library"]), ("soap", library))

    def test_a_library_or_api_that_cannot_be_used_is_not_stored_and_the_reason_is_logged(self) -> None:
        cases = {
            "missing": (self.root / "missing.so", "There is no file"),
            "not a VDDK": (Path(self._library(self.root / "other" / "libother.so", exports=False)), "does not export 'VixDiskLib_InitEx'"),
        }
        for label, (path, reason) in cases.items():
            with self.subTest(label):
                SYSTEM_STATE.clear()
                os.environ.update({"ABR_VSPHERE_API": "nbd", "ABR_VSPHERE_VDDK_LIB": str(path)})
                settings, logs = self._start()
                self.assertEqual((settings["api"], settings["vddk_library"]), ("vddk", None))
                self.assertTrue(any(reason in line for line in logs), logs)
                self.assertTrue(any("ABR_VSPHERE_API must be one of: vddk, soap; the API starts as vddk" in line for line in logs), logs)

    def test_an_abr_vmdk_tool_that_takes_no_library_file_leaves_the_vddk_directory(self) -> None:
        self._library(self.libre)
        self.launcher.write_text("#!/bin/sh\n")

        settings, logs = self._start()

        self.assertIsNone(settings["vddk_library"])
        self.assertTrue(any("follows the VDDK directory" in line for line in logs), logs)

    def test_a_server_that_already_has_data_keeps_the_vddk_directory_and_its_api_unless_server_conf_says_otherwise(self) -> None:
        self._library(self.libre)
        self._library(self.vmware)
        JOBS["j"] = {"id": "j", "name": "nightly"}

        settings, _logs = self._start()
        self.assertEqual((settings["api"], settings["vddk_library"]), ("vddk", None))
        self.assertEqual(vsphere_access.settings_dto()["effective_vddk_library"], str(self.vmware))

        SYSTEM_STATE.clear()
        os.environ["ABR_VSPHERE_API"] = "soap"
        settings, _logs = self._start()
        self.assertEqual((settings["api"], settings["vddk_library"]), ("soap", None))

    def test_an_upgraded_server_keeps_the_vmware_vddk_and_hands_its_inventories_back(self) -> None:
        self._library(self.libre)
        self._library(self.vmware)
        JOBS["j"] = {"id": "j", "name": "nightly"}
        inventory = self._vsphere()
        HYPERVISORS[inventory["id"]]["metadata"]["vsphere_transport"] = "vddk"

        self.assertEqual(vsphere_access.initialise(), 1)
        self.assertEqual(vsphere_access.initialise(), 0)

        self.assertEqual(disk_transport.global_settings()["vddk_library"], None)
        self.assertNotIn("vsphere_transport", HYPERVISORS[inventory["id"]]["metadata"])
        self.assertEqual(vsphere_access.settings_dto()["effective_vddk_library"], str(self.vmware))

    def test_a_server_without_librevddk_keeps_the_vddk_directory(self) -> None:
        JOBS["j"] = {"id": "j", "name": "nightly"}

        settings, _logs = self._start()

        self.assertEqual((settings["api"], settings["vddk_library"]), ("vddk", None))

    def test_stored_settings_are_never_replaced_by_the_starting_values(self) -> None:
        self._library(self.libre)
        disk_transport.store_global_settings("soap", None, updated_by="admin")
        os.environ.update({"ABR_VSPHERE_API": "vddk", "ABR_VSPHERE_VDDK_LIB": "librevddk"})

        self.assertEqual(vsphere_access.initialise(), 0)

        settings = disk_transport.global_settings()
        self.assertEqual((settings["api"], settings["vddk_library"], settings["updated_by"]), ("soap", None, "admin"))

    def test_the_libraries_found_on_the_server_are_listed_once_each(self) -> None:
        self._library(self.libre)
        self._library(self.vmware)
        (self.root / "tools" / "vddk-link").symlink_to(self.root / "tools" / "vddk")
        os.environ["ABR_VMDK_TOOL_VDDK_DIR"] = str(self.root / "tools" / "vddk-link")

        found = disk_transport.detected_libraries()

        self.assertEqual([(item["kind"], item["path"]) for item in found], [("librevddk", str(self.libre)), ("vmware_vddk", str(self.root / "tools" / "vddk-link" / "lib64" / "libvixDiskLib.so"))])
        self.assertEqual(vsphere_access.settings_dto()["detected_vddk_libraries"], found)

    def test_an_administrator_setting_the_same_values_changes_nothing_but_who_set_them(self) -> None:
        self._library(self.libre)
        self._start()

        settings, changed, _updated = vsphere_access.update_settings({"api": "vddk", "vddk_library": str(self.libre)}, updated_by="admin")

        self.assertEqual((changed, settings["updated_by"]), ([], "admin"))

    def test_a_fresh_install_starts_with_librevddk_from_its_own_folder(self) -> None:
        libre = self._library(self.root / "tools" / "librevddk" / "lib64" / "libvixDiskLib.so")

        settings, _logs = self._start()

        self.assertEqual(settings["vddk_library"], libre)

    def test_the_earlier_ovddk_folder_alone_is_not_taken_any_more(self) -> None:
        self._library(self.ovddk)

        settings, logs = self._start()

        self.assertEqual(settings["vddk_library"], None)
        self.assertTrue(any("LibreVDDK is not installed" in line for line in logs), logs)
        self.assertNotIn("librevddk", [item["kind"] for item in disk_transport.detected_libraries()])

    def test_with_both_folders_librevddk_is_the_one_taken(self) -> None:
        self._library(self.ovddk)
        libre = self._library(self.root / "tools" / "librevddk" / "lib64" / "libvixDiskLib.so")

        self.assertEqual(str(disk_transport.librevddk_library()), libre)
        self.assertEqual([item["kind"] for item in disk_transport.detected_libraries()].count("librevddk"), 1)

    def test_without_either_folder_the_new_one_is_named(self) -> None:
        self.assertEqual(disk_transport.librevddk_library(), self.root / "tools" / "librevddk" / "lib64" / "libvixDiskLib.so")

    def _no_move_at_start(self) -> None:
        with self.assertNoLogs(vsphere_access.logger, level="WARNING"):
            vsphere_access.initialise()

    def test_a_vmware_vddk_in_the_vddk_directory_the_administrator_chose_stays_after_a_restart(self) -> None:
        self._library(self.libre)
        self._library(self.vmware)
        versioned = self._library(self.root / "tools" / "vddk" / "lib64" / "libvixDiskLib.so.9")
        for chosen in (None, str(self.vmware), versioned):
            with self.subTest(chosen=chosen):
                disk_transport.store_global_settings("vddk", chosen, updated_by="admin")
                inventory = self._vsphere(f"vc{len(HYPERVISORS)}", vddk_library=versioned)

                self._no_move_at_start()

                self.assertEqual(disk_transport.global_settings()["vddk_library"], chosen)
                self.assertEqual(disk_transport.inventory_library_setting(HYPERVISORS[inventory["id"]]), versioned)

    def test_a_library_in_the_earlier_ovddk_folder_stays_after_a_restart(self) -> None:
        self._library(self.libre)
        earlier = self._library(self.ovddk)
        disk_transport.store_global_settings("vddk", earlier, updated_by="admin")
        inventory = self._vsphere(vddk_library=earlier)

        self._no_move_at_start()

        self.assertEqual(disk_transport.global_settings()["vddk_library"], earlier)
        self.assertEqual(disk_transport.inventory_library_setting(HYPERVISORS[inventory["id"]]), earlier)

    def test_a_stored_library_that_was_removed_is_not_replaced_at_start(self) -> None:
        self._library(self.libre)
        removed = self._library(self.root / "tools" / "vddk" / "lib64" / "libvixDiskLib.so.9")
        disk_transport.store_global_settings("vddk", removed, updated_by="admin")
        inventory = self._vsphere(vddk_library=removed)
        Path(removed).unlink()

        self._no_move_at_start()

        self.assertEqual(disk_transport.global_settings()["vddk_library"], removed)
        self.assertEqual(disk_transport.inventory_library_setting(HYPERVISORS[inventory["id"]]), removed)

    def test_a_server_left_to_the_vddk_directory_stays_there_even_without_a_library_in_it(self) -> None:
        self._library(self.libre)
        disk_transport.store_global_settings("vddk", None, updated_by="admin")

        self._no_move_at_start()

        self.assertIsNone(disk_transport.global_settings()["vddk_library"])

    def test_usable_librevddk_names_the_installed_library_only(self) -> None:
        self.assertIsNone(disk_transport.usable_librevddk())
        self._library(self.libre)
        self.assertEqual(disk_transport.usable_librevddk(), str(self.libre))
        self.launcher.write_text("#!/bin/sh\n")
        self.assertIsNone(disk_transport.usable_librevddk())

    def test_a_vddk_directory_the_administrator_set_is_left_alone(self) -> None:
        self._library(self.libre)
        own_directory = self.root / "opt-vmware"
        self._library(own_directory / "lib64" / "libvixDiskLib.so")
        os.environ["ABR_VMDK_TOOL_VDDK_DIR"] = str(own_directory)
        disk_transport.store_global_settings("vddk", None, updated_by="admin")

        vsphere_access.initialise()

        self.assertIsNone(disk_transport.global_settings()["vddk_library"])

    def test_default_follows_a_vddk_directory_the_administrator_set(self) -> None:
        self._library(self.libre)
        own_directory = self.root / "opt-vmware"
        self._library(own_directory / "lib64" / "libvixDiskLib.so")
        os.environ["ABR_VMDK_TOOL_VDDK_DIR"] = str(own_directory)
        disk_transport.store_global_settings("vddk", "/elsewhere/libvixDiskLib.so", updated_by="admin")

        settings, _changed, _updated = vsphere_access.update_settings({"vddk_library": "default"}, updated_by="admin")

        self.assertIsNone(settings["vddk_library"])

    def test_default_and_an_empty_value_choose_librevddk(self) -> None:
        self._library(self.libre)
        self._start()
        for value in ("default", "", None):
            with self.subTest(value=value):
                disk_transport.store_global_settings("vddk", "/elsewhere/libvixDiskLib.so", updated_by="admin")
                settings, _changed, _updated = vsphere_access.update_settings({"vddk_library": value}, updated_by="admin")
                self.assertEqual(settings["vddk_library"], str(self.libre))

    def test_default_without_librevddk_follows_the_vddk_directory(self) -> None:
        self._start()
        disk_transport.store_global_settings("vddk", "/elsewhere/libvixDiskLib.so", updated_by="admin")

        settings, _changed, _updated = vsphere_access.update_settings({"vddk_library": "default"}, updated_by="admin")

        self.assertIsNone(settings["vddk_library"])

    def test_a_fresh_install_with_the_shipped_librevddk_value_starts_with_librevddk(self) -> None:
        os.environ["ABR_VSPHERE_VDDK_LIB"] = "librevddk"
        libre = self._library(self.root / "tools" / "librevddk" / "lib64" / "libvixDiskLib.so")

        settings, _logs = self._start()

        self.assertEqual(settings["vddk_library"], libre)

    def _real_transport_problems(self) -> None:
        real = patch.object(disk_transport, "transport_problem", REAL_TRANSPORT_PROBLEM)
        real.start()
        self.addCleanup(real.stop)

    def test_nothing_chosen_follows_the_vmware_vddk_of_the_vddk_directory_while_it_is_there(self) -> None:
        self._library(self.libre)
        self._library(self.vmware)
        disk_transport.store_global_settings("vddk", None, updated_by="admin")

        self.assertEqual(disk_transport.unset_library(), self.vmware)
        parameters = disk_transport.session_parameters(None)
        self.assertEqual((parameters["vddk_library"], parameters["vddk_variable"]), (str(self.vmware), "ABR_VMDK_TOOL_VDDK_DIR"))

    def test_nothing_chosen_reads_with_librevddk_when_the_vddk_directory_has_no_vmware_vddk(self) -> None:
        self._real_transport_problems()
        self._library(self.libre)
        disk_transport.store_global_settings("vddk", None, updated_by="admin")

        parameters = disk_transport.session_parameters(None)

        self.assertEqual(parameters["vddk_library"], str(self.libre))
        self.assertEqual(parameters["vddk_library_source"], "vddk_directory")
        self.assertEqual(parameters["vddk_variable"], "ABR_VMDK_TOOL_VDDK_LIB")
        self.assertEqual(disk_transport.parameters_library(parameters), str(self.libre))
        self.assertIsNone(disk_transport.transport_problem("vddk"))
        self.assertIsNone(disk_transport.global_settings()["vddk_library"])
        line = disk_transport.describe_access(parameters, verb="read")
        self.assertIn(f"with the VDDK library {self.libre}", line)
        self.assertIn("(nothing chosen and the VDDK directory has no VMware VDDK)", line)

    def test_settings_show_librevddk_in_effect_without_storing_it(self) -> None:
        self._real_transport_problems()
        self._library(self.libre)
        disk_transport.store_global_settings("vddk", None, updated_by="admin")

        dto = vsphere_access.settings_dto()

        self.assertIsNone(dto["vddk_library"])
        self.assertEqual(dto["effective_vddk_library"], str(self.libre))
        self.assertEqual(dto["vddk_library_source"], "vddk_directory")
        self.assertTrue(dto["apis"]["vddk"]["available"], dto["apis"])
        inventory = self._vsphere()
        view = disk_transport.inventory_view(HYPERVISORS[inventory["id"]])
        self.assertEqual((view["effective_vddk_library"], view["vddk_library_problem"]), (str(self.libre), None))

    def test_without_librevddk_either_the_vddk_transport_says_the_vmware_vddk_is_not_installed(self) -> None:
        self._real_transport_problems()
        disk_transport.store_global_settings("vddk", None, updated_by="admin")

        self.assertIn("the VMware VDDK is not installed", disk_transport.transport_problem("vddk"))
        self.assertFalse(vsphere_access.settings_dto()["apis"]["vddk"]["available"])

    def test_a_vddk_directory_the_administrator_set_is_not_replaced_by_librevddk(self) -> None:
        self._real_transport_problems()
        self._library(self.libre)
        empty = self.root / "opt-empty"
        empty.mkdir()
        os.environ["ABR_VMDK_TOOL_VDDK_DIR"] = str(empty)

        self.assertEqual(disk_transport.unset_library(), empty / "lib64" / "libvixDiskLib.so")
        self.assertIn("ABR_VMDK_TOOL_VDDK_DIR is set to", disk_transport.transport_problem("vddk"))

    def test_a_chosen_library_that_was_removed_is_not_replaced_by_librevddk(self) -> None:
        self._real_transport_problems()
        self._library(self.libre)
        chosen = self._library(self.root / "tools" / "vddk" / "lib64" / "libvixDiskLib.so.9")
        disk_transport.store_global_settings("vddk", chosen, updated_by="admin")
        inventory = self._vsphere(vddk_library=chosen)
        Path(chosen).unlink()

        for record in (None, HYPERVISORS[inventory["id"]]):
            with self.subTest(inventory=bool(record)):
                parameters = disk_transport.session_parameters(record)
                self.assertEqual(parameters["vddk_library"], chosen)
                self.assertIn(f"There is no file {chosen}", disk_transport.transport_problem("vddk", library=disk_transport.parameters_library(parameters)))

    def test_the_shipped_default_is_librevddk(self) -> None:
        from python.srv.core.server_defaults import shipped_default

        self.assertEqual(shipped_default("ABR_VSPHERE_VDDK_LIB"), "librevddk")

