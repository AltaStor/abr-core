# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The look at a guest before its restore to another platform. A stand-in takes the place of the worker."""

from __future__ import annotations

import threading
import time
from typing import Any
from unittest.mock import patch

from python.srv.convert import payloads
from python.srv.core.mongo_db_wrapper import BACKUPS, TASKS
from python.srv.services import conversion_worker, flr_sessions, guest_inspection, rbac, restore_chains
from python.srv.services.api_errors import ApiError
from python.srv.services.conversion_worker import ConversionError
from python.srv.services.engine import chain_deletion, cross_restore, restore_start, session_records

from .cross_platform_case import CrossPlatformCase, debian, inspected

EVERY_DRIVER = ("virtio_pci", "virtio_scsi", "virtio_net", "hv_vmbus", "hv_storvsc", "hv_netvsc", "ahci")


class InspectionCase(CrossPlatformCase):
    def setUp(self) -> None:
        super().setUp()
        self.read = 0
        self.hold = threading.Event()
        self.hold.set()
        self.failure: ConversionError | None = None

    def read_guest(self, _session_id: str, _disks: Any, *, stopped: Any, on_event: Any, **_: Any) -> dict[str, Any]:
        self.read += 1
        on_event({"event": "stage", "stage": "inspect"})
        while not self.hold.wait(0.02):
            if stopped():
                raise ConversionError("stopped", "The conversion worker was stopped")
        if self.failure is not None:
            raise self.failure
        return self.guest

    def report(self, source: str = "vsphere", target: str = "mock", **conversion: Any) -> dict[str, Any]:
        return restore_start.check_conversion(self.request(source, target, conversion), guest_inspection.complete)

    def refusals(self, report: dict[str, Any]) -> list[str]:
        return [item["code"] for item in report["refusals"]]

    def sessions(self) -> list[dict[str, Any]]:
        return [task for task in TASKS.values() if task["task_type"] == "guest_inspection"]

    def while_it_reads(self) -> dict[str, Any]:
        """The report of a restore whose guest is still being read."""
        self.hold.clear()
        self.addCleanup(self.hold.set)
        with patch.object(guest_inspection, "WAIT_SECONDS", 0.1):
            return self.report()

    def wait_for_the_end(self) -> None:
        deadline = time.monotonic() + 10
        while any(task["status"] in ("running", "stopping") for task in self.sessions()):
            self.assertLess(time.monotonic(), deadline, "the inspection did not end")
            time.sleep(0.02)


class ReportTests(InspectionCase):
    def test_the_report_says_what_the_disks_hold(self) -> None:
        report = self.report()

        guest = report["guest"]
        self.assertTrue(report["allowed"])
        self.assertEqual(
            (guest["inspected"], guest["name"], guest["version"], guest["architecture"]),
            (True, "Windows Server 2025 Standard", "26100", "x86_64"),
        )
        self.assertEqual(guest["inspection"]["state"], "done")

    def test_a_guest_is_read_once_for_all_reports(self) -> None:
        self.report()
        self.report(network="dhcp")

        self.assertEqual((self.read, len(self.sessions())), (1, 1))

    def test_a_guest_that_cannot_be_changed_is_refused_and_its_disks_offered(self) -> None:
        self.guest = inspected(name="Windows Server 2016 Standard", build=14393, hibernated=True)
        report = self.report()

        self.assertEqual(self.refusals(report), ["guest_version", "guest_hibernated"])
        self.assertEqual((report["allowed"], report["disk_only_possible"]), (False, True))

    def test_a_kernel_without_the_drivers_of_the_target_is_refused(self) -> None:
        with patch.object(cross_restore, "READY_TARGETS", {"proxmox-ve"}):
            self.guest = debian("vmw_pvscsi", "virtio_pci")
            refused = self.report(target="proxmox-ve")
            guest_inspection.forget()
            self.guest = debian(*EVERY_DRIVER)
            allowed = self.report(target="proxmox-ve")

        self.assertEqual(self.refusals(refused), ["kernel_driver_missing"])
        self.assertIn("on Proxmox VE: 6.12.10-amd64 (virtio_scsi)", refused["refusals"][0]["text"])
        self.assertTrue(allowed["allowed"])

    def test_windows_needs_what_the_server_gives_it(self) -> None:
        self.guest = inspected(drivers=["vioscsi"], driver_packages=[])
        empty = payloads.Store(self.folder / "payloads", None)
        filled = payloads.Store(self.folder / "filled", self.folder / "agent.exe")
        filled.folder.mkdir()
        (filled.folder / "virtio-win-0.1.302.iso").write_bytes(b"")
        with patch.object(cross_restore, "READY_TARGETS", {"proxmox-ve"}):
            with patch.object(conversion_worker, "payload_store", lambda: empty):
                refused = self.report(target="proxmox-ve")
            with patch.object(conversion_worker, "payload_store", lambda: filled):
                allowed = self.report(target="proxmox-ve")

        self.assertEqual(self.refusals(refused), ["agent_missing", "drivers_missing"])
        self.assertTrue(refused["disk_only_possible"])
        self.assertTrue(allowed["allowed"])

    def test_the_disks_tell_the_family_when_the_restore_point_does_not(self) -> None:
        self.guest = debian(*EVERY_DRIVER)
        report = self.report("proxmox-ve")

        self.assertEqual((report["guest"]["family"], report["allowed"]), ("linux", True))
        self.assertNotIn("guest_unknown", [item["code"] for item in report["warnings"]])

    def test_nothing_is_read_for_disks_alone_or_for_a_refused_restore(self) -> None:
        alone, refused = self.report(mode="disk_only"), self.report(target="proxmox-ve")

        self.assertEqual((alone["guest"]["inspection"], alone["allowed"]), (None, True))
        self.assertEqual((refused["guest"]["inspection"], self.refusals(refused)), (None, ["target_not_ready"]))
        self.assertEqual((self.read, self.sessions()), (0, []))

    def test_a_server_without_the_tools_offers_the_disks_alone(self) -> None:
        with patch.object(flr_sessions, "installed_problem", lambda _settings: "nbdkit is not installed"):
            report = self.report()

        self.assertEqual((self.refusals(report), report["disk_only_possible"]), (["guest_not_inspected"], True))
        self.assertIn("nbdkit is not installed", report["refusals"][0]["text"])
        self.assertIsNone(report["guest"]["inspection"]["session_id"])
        self.assertEqual(self.sessions(), [])


class SessionTests(InspectionCase):
    def test_an_inspection_is_a_session_of_its_own(self) -> None:
        self.report()
        session = session_records.session_to_dto(self.sessions()[0])

        self.assertEqual((session["type"], session["state"]), ("guest_inspection", "completed"))
        self.assertEqual(session["message"], "Found Windows Server 2025 Standard in 5.2 s")

    def test_the_restore_does_not_start_while_the_guest_is_read(self) -> None:
        report = self.while_it_reads()

        self.assertEqual((report["allowed"], self.refusals(report)), (False, ["guest_inspection_running"]))
        self.assertEqual(report["guest"]["inspection"]["state"], "running")
        self.hold.set()
        self.assertTrue(self.report()["allowed"])
        self.assertEqual(self.read, 1)

    def test_the_chain_is_kept_while_it_is_read(self) -> None:
        self.while_it_reads()
        points = [BACKUPS["rp-vsphere"]]
        reading = chain_deletion._sessions_reading_chain(points)

        self.assertEqual([task["task_type"] for task in reading], ["guest_inspection"])
        with self.assertRaises(ApiError) as caught:
            chain_deletion._ensure_chain_not_read(points, "chain-vsphere", None)
        self.assertIn("delete the chain once that inspection has finished", caught.exception.message)
        self.hold.set()
        self.wait_for_the_end()
        self.assertEqual(chain_deletion._sessions_reading_chain(points), [])

    def test_it_can_be_stopped_like_any_session(self) -> None:
        session_id = self.while_it_reads()["guest"]["inspection"]["session_id"]
        session_records.stop_session(session_id)
        self.wait_for_the_end()

        self.assertEqual(TASKS[session_id]["status"], "stopped")
        report = self.report()
        self.assertEqual(self.refusals(report), ["guest_not_inspected"])
        self.assertIn("the inspection was stopped", report["refusals"][0]["text"])

    def test_a_failed_one_is_repeated_after_a_while(self) -> None:
        self.failure = ConversionError("open_failed", "nbdkit: disk.abri is missing\nnbdkit: the backup did not open")
        report = self.report()
        self.assertEqual(self.refusals(report), ["guest_not_inspected"])
        self.assertIn("disk.abri is missing; nbdkit: the backup did not open", report["refusals"][0]["text"])
        self.failure = None
        self.assertEqual(self.refusals(self.report()), ["guest_not_inspected"])

        with patch.object(guest_inspection, "FAILURE_SECONDS", 0):
            self.assertTrue(self.report()["allowed"])
        self.assertEqual([task["status"] for task in self.sessions()], ["failed", "completed"])

    def test_a_chain_that_cannot_be_read_fails_it(self) -> None:
        broken = restore_chains.RestoreChainError("The full backup of scsi0 is missing")
        with patch.object(restore_chains, "disk_chains", side_effect=broken):
            report = self.report()

        self.assertIn("The full backup of scsi0 is missing", report["refusals"][0]["text"])
        self.assertEqual([task["status"] for task in self.sessions()], ["failed"])

    def test_the_server_stops_it_and_ends_one_an_earlier_server_left(self) -> None:
        self.while_it_reads()
        guest_inspection.shutdown()
        self.assertEqual([task["status"] for task in self.sessions()], ["stopped"])

        TASKS["left"] = {"id": "left", "task_type": "guest_inspection", "status": "running", "parameters": {}}
        pending = patch.object(conversion_worker, "remove_stale", return_value=["s-9"])
        with pending, self.assertLogs(guest_inspection.LOGGER) as logs:
            self.assertEqual(guest_inspection.recover_at_startup(), 1)
        self.assertEqual(TASKS["left"]["status"], "stopped")
        self.assertIn("restored by session s-9 did not reach all of its disks", "\n".join(logs.output))

    def test_a_copy_of_the_point_is_read_by_the_manifest_of_the_copy(self) -> None:
        point_id, read = self.point("vsphere"), []
        copy = {"repository_id": self.repository["id"]}

        def chains(_point: Any, _repository: Any, *, manifest_path: str) -> list[Any]:
            read.append(manifest_path)
            return []

        with patch.object(restore_chains, "disk_chains", chains):
            for placement in (None, copy):
                guest_inspection.forget()
                guest_inspection.of_point(BACKUPS[point_id], placement=placement, manifest_path="copy/manifest.json")

        self.assertEqual(read, ["", "copy/manifest.json"])


class ApiTests(InspectionCase):
    def test_report_and_start_use_the_same_look_at_the_guest(self) -> None:
        body = self.request("vsphere", "mock", {"accept_warnings": True})
        headers = self.headers(rbac.RESTORE_OPERATOR)
        report = self.client.post("/api/v1/restore/preflight", json=body, headers=headers)
        started = self.client.post("/api/v1/restore/start", json=body, headers=headers)

        self.assertEqual((report.status_code, started.status_code), (200, 200), report.text + started.text)
        self.assertEqual(report.json()["guest"]["inspection"]["state"], "done")
        self.assertEqual(self.read, 1)

    def test_the_session_list_can_show_the_inspections_alone(self) -> None:
        self.report()
        answer = self.client.get(
            "/api/v1/sessions?type=guest_inspection", headers=self.headers(rbac.BACKUP_ADMINISTRATOR)
        )

        self.assertEqual([item["type"] for item in answer.json()["items"]], ["guest_inspection"], answer.text)


del CrossPlatformCase, InspectionCase
