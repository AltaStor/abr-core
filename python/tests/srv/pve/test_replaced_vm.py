# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS
from python.srv.plugins.pve.pve import guest_config_smbios_uuid, smbios_uuid
from python.srv.plugins.pve.pve_backup import replaced_vm
from python.srv.services.engine import job_records, job_start, point_records
from python.srv.services.engine import job_start as engine_job_start

OLD_UUID = "6f0c2a3e-1b7d-4c55-9e0a-2d4b8f1c7a90"
NEW_UUID = "c41d9e62-7a0b-4f3e-8d21-95e7b0a3f6c4"


class SmbiosUuidTests(unittest.TestCase):
    def test_the_uuid_is_read_from_any_place_in_the_option(self) -> None:
        for value in (
            f"uuid={OLD_UUID}",
            f"base64=1,uuid={OLD_UUID.upper()},manufacturer=QUJS",
            f"manufacturer=QUJS, uuid={OLD_UUID}",
        ):
            with self.subTest(value=value):
                self.assertEqual(smbios_uuid(value), OLD_UUID)

    def test_no_uuid_gives_nothing(self) -> None:
        for value in (None, "", "manufacturer=QUJS", "uuid=not-a-uuid", f"xuuid={OLD_UUID}"):
            with self.subTest(value=value):
                self.assertEqual(smbios_uuid(value), "")

    def test_the_guest_config_uuid_comes_from_the_vm_itself_not_a_snapshot(self) -> None:
        text = f"name: web\nsmbios1: uuid={OLD_UUID}\n\n[before]\nsmbios1: uuid={NEW_UUID}\n"

        self.assertEqual(guest_config_smbios_uuid(text), OLD_UUID)
        self.assertEqual(guest_config_smbios_uuid("name: web\n"), "")
        self.assertEqual(guest_config_smbios_uuid(None), "")


class ReplacedVmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(BACKUPS, {}, clear=True))

    def point(self, point_id: str, uuid: str | None, created_at: str, **extra) -> None:
        manifest = self.folder / f"{point_id}.json"
        guest_config = "name: web\n" + (f"smbios1: uuid={uuid}\n" if uuid else "")
        manifest.write_text(json.dumps({"vm_config": {"guest_config": guest_config}}))
        BACKUPS[point_id] = {
            "id": point_id,
            "job_id": "job-1",
            "vm_id": "103",
            "status": "available",
            "created_at": created_at,
            "artifact": {"manifest_path": str(manifest)},
            **extra,
        }

    def test_another_vm_under_the_vmid_is_named_with_the_point_it_differs_from(self) -> None:
        self.point("p1", OLD_UUID, "2026-12-01T10:00:00+00:00")
        self.point("p2", OLD_UUID, "2026-12-02T10:00:00+00:00")

        point, recorded = replaced_vm("job-1", "103", NEW_UUID)

        self.assertEqual((point["id"], recorded), ("p2", OLD_UUID))

    def test_the_same_vm_is_not_replaced(self) -> None:
        self.point("p1", OLD_UUID, "2026-12-01T10:00:00+00:00")

        self.assertIsNone(replaced_vm("job-1", "103", OLD_UUID))

    def test_the_newest_point_with_a_uuid_decides(self) -> None:
        self.point("p1", NEW_UUID, "2026-12-01T10:00:00+00:00")
        self.point("p2", OLD_UUID, "2026-12-02T10:00:00+00:00")
        self.point("p3", None, "2026-12-03T10:00:00+00:00")

        self.assertEqual(replaced_vm("job-1", "103", NEW_UUID)[0]["id"], "p2")
        self.assertIsNone(replaced_vm("job-1", "103", OLD_UUID))

    def test_nothing_to_compare_leaves_the_run_as_before(self) -> None:
        self.point("p1", OLD_UUID, "2026-12-01T10:00:00+00:00")
        self.point("other-job", OLD_UUID, "2026-12-02T10:00:00+00:00", job_id="job-2")
        self.point("other-vm", OLD_UUID, "2026-12-02T10:00:00+00:00", vm_id="104")
        self.point("gone", OLD_UUID, "2026-12-02T10:00:00+00:00", status="deleted")
        BACKUPS["p1"]["artifact"]["manifest_path"] = str(self.folder / "missing.json")

        self.assertIsNone(replaced_vm("job-1", "103", NEW_UUID))
        self.assertIsNone(replaced_vm("job-1", "103", ""))
        self.assertIsNone(replaced_vm("", "103", NEW_UUID))

    def test_a_point_being_deleted_does_not_count(self) -> None:
        self.point("p1", OLD_UUID, "2026-12-01T10:00:00+00:00", status="deleting")

        self.assertIsNone(replaced_vm("job-1", "103", NEW_UUID))


class BindBackupParentTests(unittest.TestCase):
    def setUp(self) -> None:
        for mapping in (HYPERVISORS, JOBS):
            self.enterContext(patch.dict(mapping, {}, clear=True))
        JOBS["job-1"] = {"id": "job-1", "name": "nightly", "repo_id": "repo-1"}
        previous = {"id": "p1", "origin": {"task_id": "run-0"}, "artifact": {"manifest_path": "/repo/p1.json"}}
        for owner, target, value in (
            (job_records, "resolve_job", lambda **kw: JOBS["job-1"]),
            (point_records, "_latest_successful_point", lambda *args: previous),
            (job_start, "persist_task", lambda task: None),
        ):
            self.enterContext(patch.object(owner, target, value))
        self.enterContext(patch("python.srv.services.backup_catalog._load_backup_manifest_payload", lambda *args: None))

    def bind(self, kind: str) -> dict:
        HYPERVISORS["inv-1"] = {"id": "inv-1", "kind": kind}
        task = {
            "id": "run-1",
            "task_type": "backup",
            "job_id": "job-1",
            "hypervisor_id": "inv-1",
            "resource_type": "virtual_machine",
            "resource_external_id": "103",
            "parameters": {"resolved_backup_type": "Incremental"},
            "logs": [],
        }
        return engine_job_start.bind_backup_parent(task)

    def lines(self, task: dict) -> list[str]:
        return [str(line.get("message")) for line in task["logs"] if "Continues this job's backup chain" in str(line.get("message"))]

    def test_a_proxmox_run_is_bound_and_leaves_the_line_to_the_plugin(self) -> None:
        task = self.bind("proxmox-ve")

        self.assertEqual((task["parameters"]["parent_point_id"], task["parameters"]["parent_task_id"]), ("p1", "run-0"))
        self.assertEqual(self.lines(task), [])

    def test_other_platforms_say_it_when_bound_as_before(self) -> None:
        for kind in ("vcenter", "hyper-v"):
            with self.subTest(kind=kind):
                task = self.bind(kind)
                self.assertEqual(task["parameters"]["parent_point_id"], "p1")
                self.assertEqual(self.lines(task), ["Continues this job's backup chain from restore point p1 (session run-0)"])


if __name__ == "__main__":
    unittest.main()
