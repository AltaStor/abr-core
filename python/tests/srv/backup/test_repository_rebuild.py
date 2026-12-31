# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv.api.auth_guard import require_session
from python.srv.backup_server import app
from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    TASKS,
)
from python.srv.services import (
    catalog_events,
    catalog_folder,
    catalog_rebuild,
    config_backup_copies,
    server_identity,
    session_manifests,
)
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    catalog_snapshots,
    chain_retention,
    job_admin,
    job_records,
    job_start,
    point_records,
)
from python.srv.services.inventory_backup import envelope as inventory_envelope
from python.srv.services.inventory_backup import sealing
from python.tests.srv.backup.disk_tool_fake import FakeDiskTool
from python.tests.srv.s3_keys import S3_KEYS

OWN_SERVER = "server-own"
OLD_SERVER = "server-old"
JOB_DAILY = "11111111-aaaa-4aaa-8aaa-000000000001"
JOB_WEEKLY = "22222222-bbbb-4bbb-8bbb-000000000002"
INVENTORY = "33333333-cccc-4ccc-8ccc-000000000003"
PASSWORD = "correct horse battery staple"
UUID_A = "6f1c2d3e-0000-4000-8000-00000000000a"
UUID_B = "6f1c2d3e-0000-4000-8000-00000000000b"


def _pve_config(smbios: str) -> dict[str, Any]:
    return {
        "name": "web-01",
        "vmid": "9500",
        "node": "pve-1",
        "source_host": "pve-1",
        "num_cpu": 2,
        "memory_mb": 1024,
        "firmware": "bios",
        "guest_os": "Linux 2.6 - 6.x kernel",
        "guest_config": f"cores: 2\nsmbios1: uuid={smbios}\nscsi0: local:vm-9500-disk-0,size=3G\n",
        "network_adapters": [
            {"label": "net0", "mac_address": "BC:24:11:00:00:01", "model": "virtio", "network": "lan"}
        ],
    }


class _Rebuild(unittest.TestCase):
    def setUp(self) -> None:
        for table in (BACKUPS, JOBS, REPOSITORIES, TASKS, HYPERVISORS):
            table.clear()
            self.addCleanup(table.clear)
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=None))
        self.enterContext(patch.object(server_identity, "_SERVER_ID", OWN_SERVER))
        self.enterContext(patch.object(session_manifests, "_MEMORY", {}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "repo"
        self.root.mkdir()
        REPOSITORIES["repo"] = {"id": "repo", "name": "Main", "type": "local", "path": str(self.root)}
        self.tool = self.enterContext(FakeDiskTool().installed())
        config_backup_copies.forget_summaries()

    def session(
        self,
        job_id: str,
        task_id: str,
        created_at: str,
        *,
        point_id: str | None = None,
        parent: tuple[str, str] | None = None,
        disks: tuple[str, ...] = ("scsi0",),
        indexed: tuple[str, ...] | None = None,
        server_id: str = OWN_SERVER,
        smbios: str = UUID_A,
        job_name: str | None = "Daily",
        manifest_format: int = 2,
        encrypted: bool = False,
    ) -> Path:
        """A session of PVE VM 9500 written in <job ID>/<VM ID>/<task ID>, with its manifest and disk indexes."""
        folder = self.root / job_id / "9500" / task_id
        folder.mkdir(parents=True)
        for name in disks if indexed is None else indexed:
            (folder / f"{name}.abri").write_bytes(b"index")
            (folder / f"{name}.abrd").write_bytes(b"data")
        manifest: dict[str, Any] = {
            "format_version": manifest_format,
            "operation": "vm-backup",
            "hypervisor_kind": "proxmox-ve",
            "hypervisor_id": INVENTORY,
            "job_id": job_id,
            "task_id": task_id,
            "vm_name": "web-01",
            "vm_external_id": "9500",
            "vm_config": _pve_config(smbios),
            "created_at": created_at,
            "resolved_backup_type": "Incremental" if parent else "ActiveFull",
            "resolved_backup_reason": "StandardIncremental" if parent else "FirstRun",
            "backup_mode": "incremental" if parent else "full",
            "compression_level": 3,
            "encryption_enabled": encrypted,
            "service_type": "Proxmox VE cluster",
            "cbt_enabled": True,
            "transferred_bytes": 1000,
            "processed_bytes": 4000,
            "logical_bytes": 4000,
            "repository_id": "repo-old",
            "pve": {
                "node": "pve-1",
                "upid": "UPID:pve-1:1",
                "archive": "backup/9500/qemu-1",
                "provider_version": "1.0.17",
            },
            "disks": [
                {
                    "index": position,
                    "drive": name,
                    "abr_backup_name": name,
                    "abr_path": f"/old/server/{job_id}/9500/{task_id}",
                    "capacity_bytes": 3 << 30,
                    "logical_sector_size": 512,
                    "physical_sector_size": 4096,
                    "store_mode": "incremental" if parent else "full",
                    "change_id": "snapshot-access:abr",
                    "datastore_path": f"local:vm-9500-disk-{position - 1}",
                }
                for position, name in enumerate(disks, start=1)
            ],
        }
        if manifest_format >= 2:
            manifest.update(
                {
                    "point_id": point_id or f"p-{task_id}",
                    "session": f"{job_id}/9500/{task_id}",
                    "job_name": job_name,
                    "job_type": "backup",
                    "inventory_id": INVENTORY,
                    "inventory_name": "PVE-Lab",
                    "inventory_kind": "proxmox-ve",
                    "repository_name": "Main",
                    "repository_type": "local",
                    "server_id": server_id,
                    "parent_point_id": parent[0] if parent else None,
                    "parent_session": f"{job_id}/9500/{parent[1]}" if parent else None,
                    "encryption_key_id": 0 if encrypted else None,
                }
            )
            (folder / "manifest.abrm").write_text(json.dumps(manifest), encoding="utf-8")
        else:
            if parent:
                manifest["parent_manifest_path"] = f"/old/server/{job_id}/9500/{parent[1]}/manifest.json"
            (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return folder

    def round_sizes(self, folder: Path) -> None:
        """Leave a session's manifest with the size of its disks in GB alone, as older vSphere sessions have it."""
        path = folder / "manifest.abrm"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for disk in manifest["disks"]:
            disk["capacity_gb"] = round(disk.pop("capacity_bytes") / (1 << 30), 2)
        path.write_text(json.dumps(manifest), encoding="utf-8")

    def rebuild(self, **options: Any) -> dict[str, Any]:
        return catalog_rebuild.rebuild_repository(REPOSITORIES["repo"], **options)

    def points(self) -> list[dict[str, Any]]:
        return sorted(BACKUPS.values(), key=lambda point: point["created_at"])


class RebuildFromManifestsTests(_Rebuild):
    def two_jobs(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")
        self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("p-t1", "t1"))
        self.session(JOB_WEEKLY, "w1", "2026-12-01T02:00:00+00:00", job_name="Weekly")
        self.session(JOB_WEEKLY, "w2", "2026-12-08T02:00:00+00:00", parent=("p-w1", "w1"), job_name="Weekly")

    def test_points_keep_their_ids_and_jobs_and_each_job_has_its_own_chain(self) -> None:
        self.two_jobs()

        report = self.rebuild()

        self.assertEqual(report["registered"]["points"], 4)
        self.assertEqual(set(BACKUPS), {"p-t1", "p-t2", "p-w1", "p-w2"})
        self.assertEqual(BACKUPS["p-t2"]["parent_point_id"], "p-t1")
        self.assertEqual(BACKUPS["p-w2"]["parent_point_id"], "p-w1")
        self.assertEqual(BACKUPS["p-t1"]["job_id"], JOB_DAILY)
        self.assertEqual(BACKUPS["p-t2"]["chain_id"], f"backup::{JOB_DAILY}::9500::repo")
        self.assertEqual(BACKUPS["p-w2"]["chain_id"], f"backup::{JOB_WEEKLY}::9500::repo")
        self.assertEqual(BACKUPS["p-t2"]["segment_id"], "p-t1")
        self.assertEqual(report["chains"], 2)
        self.assertEqual(report["point_ids"], {"manifest": 4, "derived": 0, "new": 0})
        self.assertEqual(report["written_under_repository_ids"], ["repo-old"])
        self.assertEqual(
            BACKUPS["p-t2"]["artifact"]["disks"][0]["abr_path"], str(self.root / JOB_DAILY / "9500" / "t2")
        )
        self.assertEqual(BACKUPS["p-t2"]["artifact"]["session"], f"{JOB_DAILY}/9500/t2")

    def test_missing_jobs_and_the_inventory_come_back_as_disabled_placeholders(self) -> None:
        self.two_jobs()

        report = self.rebuild()

        self.assertEqual({job["name"] for job in report["jobs"]}, {"Daily", "Weekly"})
        daily = JOBS[JOB_DAILY]
        self.assertFalse(daily["enabled"])
        self.assertIsNone(daily["schedule"])
        self.assertEqual((daily["repo_id"], daily["inventory_id"], daily["vm_ids"]), ("repo", INVENTORY, ["9500"]))
        self.assertEqual(daily["recovered"]["source"], "manifest")
        self.assertFalse(daily["recovered"]["confirmed"])
        self.assertEqual(daily["task_parameters"]["compression_level"], 3)
        inventory = HYPERVISORS[INVENTORY]
        self.assertEqual(
            (inventory["name"], inventory["kind"], inventory["status"]), ("PVE-Lab", "proxmox-ve", "placeholder")
        )
        self.assertEqual(BACKUPS["p-t1"]["inventory_name"], "PVE-Lab")

    def test_each_point_gets_its_session_back_under_its_task_id(self) -> None:
        self.two_jobs()

        report = self.rebuild()

        self.assertEqual(report["sessions_recovered"], 4)
        task = TASKS["t2"]
        self.assertEqual((task["task_type"], task["status"], task["trigger"]), ("backup", "completed", "recovered"))
        self.assertEqual((task["job_id"], task["result"]["point_id"]), (JOB_DAILY, "p-t2"))
        self.assertEqual(BACKUPS["p-t2"]["origin"]["task_id"], "t2")
        self.assertEqual(session_manifests.stored_manifest("p-t2")["point_id"], "p-t2")

    def test_the_catalog_keeps_the_details_of_the_manifest(self) -> None:
        self.two_jobs()

        self.rebuild()

        point = BACKUPS["p-t2"]
        details = point["details"]
        self.assertEqual(
            (point["server_id"], point["job_type"], point["inventory_kind"]), (OWN_SERVER, "backup", "proxmox-ve")
        )
        self.assertEqual(details["vm"]["uuid"], UUID_A)
        self.assertEqual(
            (details["vm"]["num_cpu"], details["vm"]["memory_mb"], details["vm"]["host"]), (2, 1024, "pve-1")
        )
        self.assertEqual(details["vm"]["network_adapters"][0]["mac_address"], "BC:24:11:00:00:01")
        self.assertEqual(details["backup"]["change_tracking"]["method"], "dirty-bitmap")
        self.assertEqual(details["disks"][0]["name"], "scsi0")
        self.assertEqual(details["disks"][0]["capacity_bytes"], 3 << 30)
        self.assertEqual(details["platform"]["provider_version"], "1.0.17")
        self.assertEqual(details["parent_session"], f"{JOB_DAILY}/9500/t1")
        self.assertEqual(point["artifact"]["parent_session"], f"{JOB_DAILY}/9500/t1")
        self.assertEqual(point["recovered"]["by"], "rebuild")
        dto = point_records.restore_point_to_dto(point)
        self.assertEqual((dto["session_id"], dto["server_id"]), ("t2", OWN_SERVER))
        self.assertEqual(dto["details"]["vm"]["uuid"], UUID_A)

    def test_the_points_that_came_back_are_told_but_not_those_of_an_unnamed_server(self) -> None:
        told: list[list[str]] = []
        self.addCleanup(catalog_events.remove_handlers)
        catalog_events.on_points_restored(lambda catalog: told.append(sorted(catalog["backups"])))
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")
        self.session(JOB_WEEKLY, "old", "2026-11-01T01:00:00+00:00", manifest_format=1)

        self.rebuild(dry_run=True)
        self.assertEqual(told, [])
        self.rebuild()

        self.assertEqual((told, len(BACKUPS)), ([["p-t1"]], 2))

    def test_a_second_run_registers_nothing_more(self) -> None:
        self.two_jobs()
        self.rebuild()
        self.session(JOB_DAILY, "t3", "2026-12-03T01:00:00+00:00", parent=("p-t2", "t2"))

        again = self.rebuild()

        self.assertEqual((again["already_registered"], again["registered"]["points"]), (4, 1))
        self.assertEqual(BACKUPS["p-t3"]["parent_point_id"], "p-t2")
        self.assertEqual(again["jobs"], [])
        self.assertEqual(len(BACKUPS), 5)

    def test_a_dry_run_changes_nothing(self) -> None:
        self.two_jobs()

        report = self.rebuild(dry_run=True)

        self.assertTrue(report["dry_run"])
        self.assertEqual(report["registered"]["points"], 4)
        self.assertEqual(len(report["jobs"]), 2)
        self.assertEqual((BACKUPS, JOBS, HYPERVISORS, TASKS), ({}, {}, {}, {}))

    def test_sessions_of_26_11_get_ids_derived_from_the_repository_and_the_session(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", manifest_format=1)
        self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("", "t1"), manifest_format=1)

        report = self.rebuild()

        full_id = catalog_rebuild.derived_point_id("repo-old", "t1")
        incremental_id = catalog_rebuild.derived_point_id("repo-old", "t2")
        self.assertEqual(set(BACKUPS), {full_id, incremental_id})
        self.assertEqual(BACKUPS[incremental_id]["parent_point_id"], full_id)
        self.assertEqual(report["point_ids"]["derived"], 2)
        self.assertEqual(JOBS[JOB_DAILY]["name"], f"Recovered job {JOB_DAILY[:8]}")
        self.assertEqual(
            BACKUPS[full_id]["artifact"]["manifest_path"], str(self.root / JOB_DAILY / "9500" / "t1" / "manifest.json")
        )
        self.assertEqual(BACKUPS[full_id]["details"]["manifest_format"], 1)

    def test_a_session_without_a_disk_index_is_missing_and_its_incrementals_have_a_broken_chain(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", disks=("scsi0", "scsi1"), indexed=("scsi0",))
        self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("p-t1", "t1"), disks=("scsi0", "scsi1"))

        report = self.rebuild()

        self.assertEqual(BACKUPS["p-t1"]["status"], "missing")
        self.assertEqual((BACKUPS["p-t2"]["status"], BACKUPS["p-t2"]["missing_ancestor_id"]), ("chain_broken", "p-t1"))
        self.assertEqual((report["classes"]["partial"], report["registered"]["chain_broken"]), (1, 1))

    def test_a_session_without_a_data_file_is_missing_and_says_which_file_is_gone(self) -> None:
        folder = self.session(
            JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", disks=("scsi0", "scsi1", "scsi2"), indexed=("scsi1", "scsi2")
        )
        self.session(
            JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("p-t1", "t1"), disks=("scsi0", "scsi1", "scsi2")
        )
        (folder / "scsi1.abrd").unlink()
        (folder / "scsi2.abrd").write_bytes(b"")

        report = self.rebuild()

        self.assertEqual(BACKUPS["p-t1"]["status"], "missing")
        self.assertEqual((BACKUPS["p-t2"]["status"], BACKUPS["p-t2"]["missing_ancestor_id"]), ("chain_broken", "p-t1"))
        self.assertEqual(
            report["skipped"][0]["reason"],
            "registered as missing: no index of disk backup(s) scsi0; no data file of disk backup(s) scsi1",
        )

    def test_a_session_of_26_11_whose_only_data_file_is_gone_is_registered_as_missing(self) -> None:
        (self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", manifest_format=1) / "scsi0.abrd").unlink()

        report = self.rebuild()

        self.assertEqual([point["status"] for point in BACKUPS.values()], ["missing"])
        self.assertEqual(report["classes"]["partial"], 1)

    def test_a_data_file_that_cannot_be_looked_at_is_not_taken_as_gone(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")

        class Os:
            def __getattr__(self, name: str) -> Any:
                return getattr(os, name)

            @staticmethod
            def stat(path: str, *args: Any, **kwargs: Any) -> Any:
                if str(path).endswith(".abrd"):
                    raise OSError(errno.EIO, "Input/output error")
                return os.stat(path, *args, **kwargs)

        with patch.object(catalog_rebuild, "os", Os()):
            report = self.rebuild()

        self.assertEqual((BACKUPS["p-t1"]["status"], report["classes"]["partial"]), ("available", 0))

    def test_orphans_probes_and_configuration_backups_are_not_registered(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")
        orphan = self.root / JOB_DAILY / "9500" / "t0"
        orphan.mkdir(parents=True)
        (orphan / "scsi0.abri").write_bytes(b"index")
        probe = self.root / "abr-lock-check-0a1b" / "job" / "vm" / "session"
        probe.mkdir(parents=True)
        (probe / "probe.abri").write_bytes(b"index")
        catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo_id": "repo"})

        report = self.rebuild()

        self.assertEqual(set(BACKUPS), {"p-t1"})
        self.assertEqual((report["sessions_found"], report["classes"]["orphan"]), (2, 1))
        self.assertIn("no manifest", report["skipped"][0]["reason"])
        self.assertFalse(report["config_backup"]["used"])
        self.assertEqual(report["config_backup"]["servers"], {OWN_SERVER: 1})
        self.assertIn(f"1 of server {OWN_SERVER}", report["config_backup"]["hint"])

    def test_sessions_of_another_server_are_skipped_unless_this_server_goes_on_as_it(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", server_id=OLD_SERVER)

        skipped = self.rebuild()

        self.assertEqual((skipped["classes"]["foreign"], skipped["server"]["foreign"]), (1, {OLD_SERVER: 1}))
        self.assertEqual(BACKUPS, {})

        adopted = self.rebuild(adopt_server_id=OLD_SERVER)

        self.assertEqual(set(BACKUPS), {"p-t1"})
        self.assertEqual(adopted["server"]["adopted"], OLD_SERVER)
        self.assertEqual(server_identity.server_id(), OLD_SERVER)

    def test_a_server_with_restore_points_does_not_take_another_server_id(self) -> None:
        BACKUPS["own"] = {"id": "own", "repository_id": "elsewhere", "created_at": "2026-11-01T00:00:00+00:00"}
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", server_id=OLD_SERVER)

        with self.assertRaises(ApiError) as caught:
            self.rebuild(adopt_server_id=OLD_SERVER)

        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "server_has_points"))

    def test_an_incremental_on_another_guest_under_the_same_vmid_is_not_linked(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", smbios=UUID_A)
        self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("p-t1", "t1"), smbios=UUID_B)

        report = self.rebuild()

        self.assertEqual(BACKUPS["p-t2"]["status"], "chain_broken")
        self.assertIsNone(BACKUPS["p-t2"]["parent_point_id"])
        self.assertIn("SMBIOS UUID", report["broken_links"][0]["reason"])

    def test_an_incremental_whose_parent_lacks_a_disk_it_continues_is_not_linked(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", disks=("scsi0",))
        self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("p-t1", "t1"), disks=("scsi0", "scsi1"))

        report = self.rebuild()

        self.assertEqual(BACKUPS["p-t2"]["status"], "chain_broken")
        self.assertIn("holds no backup of disk scsi1", report["broken_links"][0]["reason"])

    def test_an_incremental_naming_a_parent_that_is_gone_links_to_the_newest_earlier_session_by_time(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")
        self.session(JOB_DAILY, "t3", "2026-12-03T01:00:00+00:00", parent=("p-t2", "t2"))

        report = self.rebuild()

        self.assertEqual(BACKUPS["p-t3"]["parent_point_id"], "p-t1")
        self.assertEqual(report["fallback_links"][0]["parent_point_id"], "p-t1")

    def test_an_encrypted_chain_is_named_as_having_no_key(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", encrypted=True)

        report = self.rebuild()

        self.assertEqual(report["encrypted_chains_without_keys"], [f"backup::{JOB_DAILY}::9500::repo"])
        self.assertEqual(BACKUPS["p-t1"]["encryption_key_id"], 0)
        self.assertTrue(JOBS[JOB_DAILY]["task_parameters"]["encryption_enabled"])


class BulkReadTests(_Rebuild):
    """meta_load --recursive and info --recursive, one run of the tool for all sessions."""

    # A size in GB rounds to 3.0, and its bytes differ from 3 GB
    SIZE = (3 << 30) + (1 << 20)

    def chain(self) -> tuple[Path, Path]:
        full = self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")
        incremental = self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("p-t1", "t1"))
        return full, incremental

    def capacity(self, point_id: str) -> int:
        return BACKUPS[point_id]["details"]["disks"][0]["capacity_bytes"]

    def test_the_manifests_come_from_one_run_of_the_tool(self) -> None:
        self.chain()

        report = self.rebuild()

        self.assertEqual(report["registered"]["points"], 2)
        self.assertEqual((self.tool.trees, self.tool.loaded), ([("meta_load", str(self.root))], []))

    def test_a_tool_without_recursive_reads_loads_each_manifest(self) -> None:
        self.chain()
        self.tool.recursive = False

        report = self.rebuild()

        self.assertEqual(report["registered"]["points"], 2)
        self.assertEqual((self.tool.trees, len(self.tool.loaded)), ([], 2))

    def test_disks_of_older_sessions_get_their_exact_size_from_their_backups(self) -> None:
        for folder in self.chain():
            self.round_sizes(folder)
        for task_id in ("t1", "t2"):
            self.tool.infos[f"{JOB_DAILY}/9500/{task_id}/scsi0"] = {"sectors": self.SIZE // 512, "sector_size": 512}

        report = self.rebuild()

        self.assertIn(("info", str(self.root)), self.tool.trees)
        self.assertEqual((self.capacity("p-t1"), self.capacity("p-t2")), (self.SIZE, self.SIZE))
        self.assertEqual(report["broken_links"], [])

    def test_a_verify_after_the_rebuild_takes_the_exact_sizes_it_added_for_no_change(self) -> None:
        folders = self.chain()
        for folder, task_id in zip(folders, ("t1", "t2"), strict=True):
            self.round_sizes(folder)
            self.tool.infos[f"{JOB_DAILY}/9500/{task_id}/scsi0"] = {"sectors": self.SIZE // 512, "sector_size": 512}
        before = {folder: (folder / "manifest.abrm").read_text() for folder in folders}
        self.rebuild()

        found = session_manifests.manifest_findings(self.points())

        self.assertEqual(found, ([], []))
        self.assertEqual({folder: (folder / "manifest.abrm").read_text() for folder in folders}, before)
        self.assertEqual(session_manifests.restore_manifest(BACKUPS["p-t1"])["disks"][0]["capacity_bytes"], self.SIZE)

    def test_an_exact_size_links_to_a_parent_that_has_the_rounded_one(self) -> None:
        full, _incremental = self.chain()
        self.round_sizes(full)
        self.tool.recursive = False

        report = self.rebuild()

        self.assertEqual(BACKUPS["p-t2"]["parent_point_id"], "p-t1")
        self.assertEqual(report["broken_links"], [])

    def test_points_in_a_locked_s3_repository_learn_until_when_they_are_held(self) -> None:
        REPOSITORIES["repo"] = {"id": "repo", "name": "Main", "type": "s3", "s3": {"bucket": "abr", **S3_KEYS}}
        self.tool.bucket_root = self.root
        self.tool.object_lock = "compliance"
        self.chain()
        for task_id, until in (("t1", "2027-01-01T00:00:00Z"), ("t2", "2027-01-02T00:00:00Z")):
            self.tool.infos[f"{JOB_DAILY}/9500/{task_id}/scsi0"] = {"retention_till": until}

        self.rebuild()

        self.assertEqual(
            [point["immutability_expires_at"] for point in self.points()],
            ["2027-01-01T00:00:00+00:00", "2027-01-02T00:00:00+00:00"],
        )


class RecoveredJobTests(_Rebuild):
    def setUp(self) -> None:
        super().setUp()
        self.session(JOB_DAILY, "t1", "2026-01-01T01:00:00+00:00")
        self.rebuild()

    def test_retention_keeps_the_points_of_a_job_no_admin_has_confirmed(self) -> None:
        report = chain_retention.new_retention_report(job_records.resolve_job(record_id=JOB_DAILY), "9500", "repo")

        chain_retention.apply_retention_to_chain(
            job_records.resolve_job(record_id=JOB_DAILY), vm_id="9500", repository_id="repo", report=report
        )

        self.assertIn("not confirmed", report["skipped_reason"])
        self.assertIn("p-t1", BACKUPS)

    def test_the_job_is_enabled_only_with_a_complete_inventory_and_its_retention(self) -> None:
        full = {"active_full_schedule": {"type": "weekly", "days": ["sunday"], "time": "02:00"}}
        with self.assertRaises(ApiError) as inventory_first:
            job_admin.edit_job_record(JOB_DAILY, {"enabled": True, "retention_days": 30, **full})
        self.assertIn("inventory is not complete", inventory_first.exception.message)
        HYPERVISORS[INVENTORY] = {**HYPERVISORS[INVENTORY], "status": "connected", "address": "pve-1"}
        with self.assertRaises(ApiError) as retention_first:
            job_admin.edit_job_record(JOB_DAILY, {"enabled": True, **full})
        self.assertIn("--retention-days", retention_first.exception.message)

        enabled = job_admin.edit_job_record(JOB_DAILY, {"enabled": True, "retention_days": 30, **full})

        self.assertTrue(enabled["enabled"])
        self.assertTrue(JOBS[JOB_DAILY]["recovered"]["confirmed"])
        self.assertFalse(job_records.recovered_job_unconfirmed(JOBS[JOB_DAILY]))

    def test_a_job_no_admin_has_confirmed_does_not_start(self) -> None:
        with self.assertRaises(ApiError) as caught:
            job_start.start_job_record(JOB_DAILY)

        self.assertEqual(caught.exception.code, "recovered_job_not_ready")


class RebuildWithConfigBackupTests(_Rebuild):
    def setUp(self) -> None:
        super().setUp()
        # The old server: its catalog with a job, an inventory and two points, saved as a configuration backup
        self.enterContext(patch.object(server_identity, "_SERVER_ID", OLD_SERVER))
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", server_id=OLD_SERVER)
        self.session(JOB_DAILY, "t2", "2026-12-02T01:00:00+00:00", parent=("p-t1", "t1"), server_id=OLD_SERVER)
        self.rebuild()
        BACKUPS["p-t1"]["gfs_marks"] = {"weekly": True, "monthly": False, "yearly": False}
        BACKUPS["p-t1"]["encryption_key"] = "the-old-key"
        JOBS[JOB_DAILY] = {
            **JOBS[JOB_DAILY],
            "name": "Daily",
            "enabled": True,
            "schedule": {"kind": "daily", "time": "01:00", "timezone": "UTC", "enabled": True},
            "retention_days": 30,
            "recovered": None,
        }
        HYPERVISORS[INVENTORY] = {
            **HYPERVISORS[INVENTORY],
            "status": "connected",
            "address": "pve-1",
            "metadata": {"credentials": {"username": "root@pam", "password": "secret"}},
            "recovered": None,
        }
        REPOSITORIES["repo"] = {**REPOSITORIES["repo"], "id": "repo"}
        catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo_id": "repo"})
        # A session after the backup, then the catalog is lost and a new server starts with an empty one
        self.session(JOB_DAILY, "t3", "2026-12-03T01:00:00+00:00", parent=("p-t2", "t2"), server_id=OLD_SERVER)
        for table in (BACKUPS, JOBS, TASKS, HYPERVISORS):
            table.clear()
        session_manifests._MEMORY.clear()
        self.enterContext(patch.object(server_identity, "_SERVER_ID", OWN_SERVER))
        self.tool.loaded.clear()

    def test_points_jobs_and_inventories_come_back_from_it_and_only_newer_sessions_are_read(self) -> None:
        report = self.rebuild(password=PASSWORD)

        self.assertEqual(
            report["registered"],
            {"points": 3, "from_config_backup": 2, "from_manifests": 1, "missing": 0, "chain_broken": 0},
        )
        self.assertEqual(self.tool.loaded, [str(self.root / JOB_DAILY / "9500" / "t3" / "manifest.abrm")])
        self.assertEqual(BACKUPS["p-t1"]["gfs_marks"]["weekly"], True)
        self.assertEqual(BACKUPS["p-t1"]["encryption_key"], "the-old-key")
        self.assertEqual(BACKUPS["p-t3"]["parent_point_id"], "p-t2")
        self.assertEqual(BACKUPS["p-t3"]["chain_id"], BACKUPS["p-t1"]["chain_id"])
        self.assertEqual(HYPERVISORS[INVENTORY]["metadata"]["credentials"]["username"], "root@pam")
        job = JOBS[JOB_DAILY]
        self.assertEqual((job["retention_days"], job["enabled"]), (30, False))
        self.assertEqual(
            job["recovered"], {**job["recovered"], "source": "config-backup", "confirmed": True, "was_enabled": True}
        )
        self.assertFalse(job_records.recovered_job_unconfirmed(job))
        self.assertTrue(report["config_backup"]["used"])
        self.assertEqual(report["config_backup"]["points"], 2)
        self.assertEqual(report["server"]["adopted"], OLD_SERVER)
        self.assertEqual(server_identity.server_id(), OLD_SERVER)
        self.assertIn("t1", TASKS)

    def test_a_wrong_password_is_refused_and_nothing_is_registered(self) -> None:
        with self.assertRaises(ApiError) as caught:
            self.rebuild(password="not the password")

        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "wrong_password"))
        self.assertEqual(BACKUPS, {})

    def test_without_its_password_the_sessions_of_the_old_server_need_it_to_be_adopted(self) -> None:
        report = self.rebuild()

        self.assertEqual(report["classes"]["foreign"], 3)
        self.assertEqual(report["config_backup"]["used"], False)

    def third_server(self) -> None:
        """Another server of the same repository, whose newest configuration backup is newer than the old server's."""
        with patch.object(server_identity, "_SERVER_ID", "server-third"):
            catalog_snapshots.export_catalog_snapshot({"password": PASSWORD, "repo_id": "repo"})

    def test_with_the_backups_of_several_servers_the_one_to_take_has_to_be_named(self) -> None:
        self.third_server()

        with self.assertRaises(ApiError) as caught:
            self.rebuild(password=PASSWORD)

        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "config_backup_server_needed"))
        self.assertEqual(BACKUPS, {})
        for options in ({"from_server": OLD_SERVER}, {"adopt_server_id": OLD_SERVER}):
            with self.subTest(options=options):
                report = self.rebuild(password=PASSWORD, dry_run=True, **options)

                self.assertEqual(report["registered"]["from_config_backup"], 2)
                self.assertEqual(report["config_backup"]["server_id"], OLD_SERVER)

    def test_a_server_with_restore_points_does_not_take_the_backup_of_another_unasked(self) -> None:
        BACKUPS["own"] = {"id": "own", "repository_id": "elsewhere", "created_at": "2026-11-01T00:00:00+00:00"}

        with self.assertRaises(ApiError) as caught:
            self.rebuild(password=PASSWORD)
        named = self.rebuild(password=PASSWORD, from_server=OLD_SERVER)

        self.assertEqual(caught.exception.code, "config_backup_server_needed")
        self.assertEqual(named["registered"]["points"], 3)
        self.assertEqual(server_identity.server_id(), OWN_SERVER)

    def test_an_archive_of_another_server_put_into_the_folder_is_refused(self) -> None:
        folder = self.root / ".abr-catalog"
        planted = folder / OWN_SERVER
        planted.mkdir()
        for backup in (folder / OLD_SERVER).glob("config-*.abrm"):
            self.assertTrue(catalog_folder.is_config_backup_name(backup.stem))
            (planted / backup.name).write_bytes(backup.read_bytes())

        with self.assertRaises(ApiError) as caught:
            self.rebuild(password=PASSWORD)

        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "invalid_config_backup"))
        self.assertIn(f"in the folder of server {OWN_SERVER}", caught.exception.message)
        self.assertEqual((BACKUPS, server_identity.server_id()), ({}, OWN_SERVER))


class RebuildApiTests(_Rebuild):
    def setUp(self) -> None:
        super().setUp()
        app.dependency_overrides[require_session] = lambda: {
            "user_id": "u",
            "user_name": "admin",
            "role": "administrator",
        }
        self.addCleanup(app.dependency_overrides.pop, require_session, None)
        self.client = self.enterContext(TestClient(app))
        for table in (BACKUPS, JOBS, TASKS, HYPERVISORS):
            table.clear()
        REPOSITORIES.clear()
        REPOSITORIES["repo"] = {"id": "repo", "name": "Main", "type": "local", "path": str(self.root)}
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")

    def test_a_dry_run_and_a_rebuild_through_the_api(self) -> None:
        dry = self.client.post("/api/v1/repositories/repo/rebuild", json={"dry_run": True})

        self.assertEqual(dry.status_code, 200, dry.text)
        self.assertEqual((dry.json()["registered"]["points"], dry.json()["session_id"]), (1, None))
        self.assertEqual(BACKUPS, {})

        done = self.client.post("/api/v1/repositories/repo/rebuild", json={})

        self.assertEqual(done.status_code, 200, done.text)
        body = done.json()
        self.assertEqual(body["registered"]["points"], 1)
        session = TASKS[body["session_id"]]
        self.assertEqual((session["task_type"], session["status"]), ("repository-rebuild", "completed"))
        self.assertEqual(session["result"]["report"]["registered"]["points"], 1)
        listed = self.client.get("/api/v1/restore/points", params={"vm": "9500"})
        self.assertEqual(listed.status_code, 200, listed.text)
        point = listed.json()["items"][0]
        self.assertEqual((point["id"], point["session_id"], point["server_id"]), ("p-t1", "t1", OWN_SERVER))
        self.assertEqual(point["details"]["vm"]["uuid"], UUID_A)
        self.assertEqual(point["recovered"]["by"], "rebuild")


class InventoryBackupEnvelopeTests(_Rebuild):
    """S5: a placeholder inventory takes its name, cluster and nodes from the envelope of its inventory backup."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(catalog_rebuild, "load_metadata_to_file", self.tool.load_to_file))

    def inventory_backup(self, created_at: str, name: str, nodes: tuple[str, ...] = ("pve-1", "pve-2")) -> str:
        """An inventory backup of INVENTORY in the repository's folder .abr-inventory, as an inventory-backup job
        leaves it."""
        document = inventory_envelope.make_envelope(
            platform="proxmox-ve",
            platform_version="9.3.1",
            product_version="1.4.0",
            server_id=OLD_SERVER,
            inventory_id=INVENTORY,
            inventory_name=name,
            cluster_name="lab",
            node_names=list(nodes),
            created_at=created_at,
            parts=["cluster", *[f"nodes/{node}" for node in nodes]],
            counts={"files": 10, "links": 2, "guests": 1, "nodes": len(nodes)},
            sizes={"content_bytes": 1000, "archive_bytes": 500},
            partial=False,
            slots=sealing.make_slots(sealing.new_data_key(), password=PASSWORD, iterations=1000),
        )
        sealed = self.root.parent / "sealed"
        sealed.write_bytes(b"sealed archive")
        object_name = inventory_envelope.object_name(INVENTORY, created_at)
        (self.root / ".abr-inventory").mkdir(mode=0o750, exist_ok=True)
        inventory_envelope.write_object(self.root / ".abr-inventory" / f"{object_name}.abrm", document, sealed)
        return object_name

    def test_the_newest_envelope_names_the_inventory_its_cluster_and_nodes(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", manifest_format=1)
        self.inventory_backup("2026-12-10T02:00:00Z", "Old-Lab", ("pve-1",))
        newest = self.inventory_backup("2026-12-11T02:00:00Z", "PVE-Lab")

        report = self.rebuild()

        inventory = HYPERVISORS[INVENTORY]
        self.assertEqual((inventory["name"], inventory["kind"]), ("PVE-Lab", "proxmox-ve"))
        backup = inventory["recovered"]["inventory_backup"]
        self.assertEqual(
            (backup["name"], backup["cluster_name"], backup["node_names"]), (newest, "lab", ["pve-1", "pve-2"])
        )
        self.assertIn("cluster lab with the nodes pve-1, pve-2", inventory["description"])
        self.assertEqual(report["inventories"][0]["inventory_backup"], newest)
        self.assertEqual(report["inventory_backups"], {"inventories": 1, "used": 1, "problems": []})
        self.assertEqual(inventory["metadata"], {"credentials": {}})
        # The folder of inventory backups is no session of any kind
        self.assertEqual((report["sessions_found"], report["classes"]["orphan"]), (1, 0))

    def test_the_name_in_the_manifests_wins_and_the_envelope_adds_the_cluster(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00")
        self.inventory_backup("2026-12-11T02:00:00Z", "Renamed-Lab")

        self.rebuild()

        inventory = HYPERVISORS[INVENTORY]
        self.assertEqual(inventory["name"], "PVE-Lab")
        self.assertEqual(inventory["recovered"]["inventory_backup"]["cluster_name"], "lab")

    def test_an_envelope_that_cannot_be_read_leaves_the_placeholder_as_before(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", manifest_format=1)
        name = inventory_envelope.object_name(INVENTORY, "2026-12-11T02:00:00Z")
        (self.root / ".abr-inventory").mkdir(mode=0o750)
        (self.root / ".abr-inventory" / f"{name}.abrm").write_text("not an envelope", encoding="utf-8")

        report = self.rebuild()

        inventory = HYPERVISORS[INVENTORY]
        self.assertTrue(inventory["name"].startswith("Recovered Proxmox VE"))
        self.assertNotIn("inventory_backup", inventory["recovered"])
        self.assertEqual(report["inventory_backups"]["used"], 0)
        self.assertIn(f"Inventory backup {name} cannot be read", report["inventory_backups"]["problems"][0])

    def test_a_dry_run_reads_the_envelope_and_writes_nothing(self) -> None:
        self.session(JOB_DAILY, "t1", "2026-12-01T01:00:00+00:00", manifest_format=1)
        newest = self.inventory_backup("2026-12-11T02:00:00Z", "PVE-Lab")

        report = self.rebuild(dry_run=True)

        self.assertEqual(report["inventories"][0]["inventory_backup"], newest)
        self.assertNotIn(INVENTORY, HYPERVISORS)


if __name__ == "__main__":
    unittest.main()
