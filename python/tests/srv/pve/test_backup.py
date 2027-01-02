# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from pymongo.errors import ServerSelectionTimeoutError

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    RESOURCES_BY_HV,
    TASKS,
)
from python.srv.core.s3_diagnosis import S3Reply
from python.srv.core.task_executor import TaskStopRequested
from python.srv.plugins.pve import pve_backup
from python.srv.plugins.pve.node_helper import NodeHelperError, NodeHelperUnsupported
from python.srv.plugins.pve.pve import PveAccess
from python.srv.plugins.pve.pve_api import PveApiError, PveTaskLost
from python.srv.plugins.pve.pve_backup import (
    PveBackupError,
    TaskLog,
    TaskStop,
    build_run_file,
    disk_bitmaps,
    disk_outputs,
    drive_device,
    exported_sizes,
    fleecing_storage,
    immutability_option,
    last_vzdump_task,
    node_repository,
    run_pve_backup,
    session_kind,
    unseen_runs,
)
from python.srv.services import backup_catalog, catalog_events
from python.tests.srv.pve.fake_helper import FakeHelper

UPID = "UPID:node1:0004B3A2:01C9F3E1:691F0A2B:vzdump:9002:abr@pve!altastor-inv1:"
ENV = {"ALTASTOR_PVE_PARALLEL_DISKS": "4", "ALTASTOR_PVE_RUN_FILE_MINUTES": "60"}
FREEZE = "INFO: issuing guest-agent 'fs-freeze' command"
THAW = "INFO: issuing guest-agent 'fs-thaw' command"

S3 = {
    "id": "repo-s3",
    "name": "S3",
    "type": "s3",
    "metadata": {
        "s3": {
            "bucket": "backups",
            "prefix": "pve",
            "endpoint_url": "http://s3.example.com:9000/",
            "region": "us-east-1",
            "access_key": "abr-dev",
            "secret_key": "s3-secret",
            "path_style": True,
        }
    },
}

OLD_UUID = "6f0c2a3e-1b7d-4c55-9e0a-2d4b8f1c7a90"
NEW_UUID = "c41d9e62-7a0b-4f3e-8d21-95e7b0a3f6c4"
PARENT = {"parent_point_id": "point-old", "parent_task_id": "run-0"}
CONTINUES = "Continues this job's backup chain"

CONFIG = {
    "name": "web",
    "scsi0": "local-lvm:vm-9002-disk-1,size=5G",
    "efidisk0": "local-lvm:vm-9002-disk-0,size=528K",
    "tpmstate0": "local-lvm:vm-9002-disk-2,size=4M",
    "scsi1": "local-lvm:vm-9002-disk-3,backup=0,size=1G",
    "ide2": "none,media=cdrom",
    "digest": "abc123",
}


def _disks() -> list[dict]:
    return [
        {
            "drive": "scsi0",
            "capacity_bytes": 5 << 30,
            "storage": "local-lvm",
            "datastore_path": "local-lvm:vm-9002-disk-1",
            "format": "raw",
        },
        {
            "drive": "efidisk0",
            "capacity_bytes": 528 << 10,
            "storage": "local-lvm",
            "datastore_path": "local-lvm:vm-9002-disk-0",
            "format": "raw",
        },
        {
            "drive": "tpmstate0",
            "capacity_bytes": 4 << 20,
            "storage": "local-lvm",
            "datastore_path": "local-lvm:vm-9002-disk-2",
            "format": "raw",
        },
    ]


class RepositoryTests(unittest.TestCase):
    def test_an_s3_repository_is_its_bucket_and_the_sessions_prefix(self):
        repository, secrets = node_repository(S3, "pve/web/task-1", "pve1.example.com")
        self.assertEqual(
            repository,
            {
                "mode": "s3",
                "folder": "backups",
                "path": "pve/web/task-1",
                "s3": {
                    "access_key": "abr-dev",
                    "path_style": True,
                    "verify_tls": True,
                    "endpoint": "http://s3.example.com:9000",
                    "region": "us-east-1",
                },
            },
        )
        self.assertEqual(secrets, {"secret_key": "s3-secret"})

    def test_an_s3_repository_without_keys_cannot_be_used_from_a_node(self):
        profile_only = {
            **S3,
            "metadata": {"s3": {**S3["metadata"]["s3"], "access_key": "", "secret_key": "", "profile": "s3"}},
        }
        with self.assertRaisesRegex(PveBackupError, "S3 repository .* has no access key and secret key"):
            node_repository(profile_only, "pve/web/task-1", "pve1.example.com")

    def test_an_smb_repository_is_its_share_the_chain_folder_and_the_session(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        smb = {
            "id": "repo-smb",
            "name": "NAS",
            "type": "smb",
            "path": str(root),
            "server": "nas",
            "share": "backups",
            "username": "CORP\\backup",
            "password": "share-secret",
        }
        repository, secrets = node_repository(smb, str(root / "web" / "task-1"), "pve1.example.com")
        self.assertEqual(
            repository,
            {
                "mode": "file",
                "folder": "web",
                "path": "task-1",
                "smb": {
                    "share": "//nas/backups",
                    "username": "backup",
                    "version": "3.1.1",
                    "seal": True,
                    "domain": "CORP",
                },
            },
        )
        self.assertEqual(secrets, {"smb_password": "share-secret"})

    def test_in_lock_mode_the_nodes_get_the_host_account_and_never_the_repositorys(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        smb = {
            "id": "repo-smb",
            "name": "NAS",
            "type": "smb",
            "path": str(root),
            "server": "nas",
            "share": "backups",
            "username": "CORP\\abr-core",
            "password": "core-secret",
            "metadata": {"host_username": "abr-hosts@corp.example.com", "host_password": "hosts-secret"},
        }
        repository, secrets = node_repository(smb, str(root / "web" / "task-1"), "pve1.example.com")
        self.assertEqual(repository["smb"]["username"], "abr-hosts")
        self.assertEqual(repository["smb"]["domain"], "corp.example.com")
        self.assertEqual(secrets, {"smb_password": "hosts-secret"})

    def test_a_share_without_an_account_is_refused_with_the_fix(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        smb = {"id": "repo-smb", "name": "NAS", "type": "smb", "path": str(root), "server": "nas", "share": "backups"}
        with self.assertRaisesRegex(PveBackupError, 'no account for the Hyper-V hosts.*abr repo edit --name "NAS"'):
            node_repository(smb, str(root / "web" / "task-1"), "pve1.example.com")

    def test_a_local_repository_this_appliance_shares_is_reached_at_its_address_toward_the_node(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        local = {
            "id": "repo-local",
            "name": "Local",
            "type": "smb",
            "path": str(root),
            "share": "abr-local",
            "username": "abr-share",
            "metadata": {"support_hyperv": True},
        }
        with patch("python.srv.plugins.hyperv.vhdx_tool.appliance_address_toward", return_value="backup.example.com"):
            repository, _secrets = node_repository(local, str(root / "web" / "task-1"), "pve1.example.com")
        self.assertEqual(repository["smb"]["share"], "//backup.example.com/abr-local")

    def test_a_folder_of_this_appliance_alone_is_refused(self):
        local = {"id": "repo-local", "name": "Local-Repo-1", "type": "local", "path": "/srv/backups"}
        with self.assertRaisesRegex(
            PveBackupError, 'PVE VMs need an S3 or SMB repository.*abr repo share add --name "Local-Repo-1"'
        ):
            node_repository(local, "/srv/backups/web/task-1", "pve1.example.com")

    def test_immutability_is_passed_as_days_or_a_date(self):
        self.assertIsNone(immutability_option(S3))
        with patch.object(
            pve_backup, "disk_tool_immutability_args", return_value=["--immutable", "governance", "--retention", "7"]
        ):
            self.assertEqual(immutability_option(S3), {"mode": "governance", "retention_days": 7})
        with patch.object(
            pve_backup,
            "disk_tool_immutability_args",
            return_value=["--immutable", "compliance", "--retention-till", "2027-01-01T00:00:00Z"],
        ):
            self.assertEqual(immutability_option(S3), {"mode": "compliance", "retention_till": "2027-01-01T00:00:00Z"})


class RunFileTests(unittest.TestCase):
    def test_bitmaps_keep_a_disk_the_previous_backup_had_at_the_same_size(self):
        previous = {
            "disks": [
                {"drive": "scsi0", "capacity_bytes": 5 << 30},
                {"drive": "efidisk0", "capacity_bytes": 1},
                {"drive": "tpmstate0", "capacity_bytes": 4 << 20},
            ]
        }
        self.assertEqual(
            disk_bitmaps(_disks(), previous, True), {"scsi0": "use", "efidisk0": "new", "tpmstate0": "new"}
        )
        self.assertEqual(
            disk_bitmaps(_disks(), previous, False), {"scsi0": "new", "efidisk0": "new", "tpmstate0": "new"}
        )
        self.assertEqual(disk_bitmaps(_disks(), None, True)["scsi0"], "new")

    def test_bitmaps_compare_the_configured_size_of_an_efi_disk_not_the_exported_one(self):
        disks = [dict(disk, capacity_bytes=4 << 20) if disk["drive"] == "efidisk0" else disk for disk in _disks()]
        previous = {
            "disks": [
                {"drive": "scsi0", "capacity_bytes": 5 << 30, "configured_bytes": 5 << 30},
                {"drive": "efidisk0", "capacity_bytes": 528 << 10, "configured_bytes": 4 << 20},
            ]
        }
        self.assertEqual(disk_bitmaps(disks, previous, True)["efidisk0"], "use")
        resized = [dict(disk, capacity_bytes=8 << 20) if disk["drive"] == "efidisk0" else disk for disk in disks]
        self.assertEqual(disk_bitmaps(resized, previous, True)["efidisk0"], "new")
        older = {"disks": [{"drive": "efidisk0", "capacity_bytes": 528 << 10}]}
        self.assertEqual(disk_bitmaps(disks, older, True)["efidisk0"], "new")

    def test_the_run_file_expects_an_efi_disk_at_the_size_pve_exported_before(self):
        disks = [dict(disk, capacity_bytes=4 << 20) if disk["drive"] == "efidisk0" else disk for disk in _disks()]
        previous = {
            "disks": [
                {"drive": "scsi0", "capacity_bytes": 5 << 30, "configured_bytes": 5 << 30},
                {"drive": "efidisk0", "capacity_bytes": 528 << 10, "configured_bytes": 4 << 20},
                {"drive": "tpmstate0", "capacity_bytes": 4 << 20, "configured_bytes": 4 << 20},
            ]
        }
        bitmaps = disk_bitmaps(disks, previous, True)
        self.assertEqual(
            exported_sizes(disks, previous, bitmaps),
            {"scsi0": 5 << 30, "efidisk0": 528 << 10, "tpmstate0": 4 << 20},
        )
        self.assertEqual(exported_sizes(disks, None, disk_bitmaps(disks, None, True))["efidisk0"], 4 << 20)

    def test_the_run_file_names_each_disk_by_its_drive_and_carries_only_given_secrets(self):
        now = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
        with patch.dict("os.environ", ENV):
            run = build_run_file(
                run_id="task-1",
                task_user="abr@pve!altastor-inv1",
                storage="abr",
                vmid="9002",
                repository={"mode": "s3", "folder": "b", "path": "p"},
                secrets={"secret_key": "s", "smb_password": ""},
                disks=_disks(),
                bitmaps={"scsi0": "use", "efidisk0": "use", "tpmstate0": "new"},
                compression=5,
                immutability={"mode": "governance", "retention_days": 7},
                now=now,
                fleecing_storage="local-lvm",
            )
        self.assertEqual((run["format"], run["version"], run["kind"], run["vmid"]), ("abr-pve-run", 1, "backup", 9002))
        self.assertEqual((run["created"], run["expires"]), ("2026-11-20T10:00:00Z", "2026-11-20T11:00:00Z"))
        self.assertEqual(
            run["options"],
            {
                "compression": 5,
                "parallel_disks": 4,
                "immutability": {"mode": "governance", "retention_days": 7},
                "fleecing_storage": "local-lvm",
            },
        )
        self.assertEqual(
            run["disks"],
            {
                "drive-scsi0": {"name": "scsi0", "bitmap": "use", "size": 5 << 30, "progress_timeout": 900},
                "drive-efidisk0": {"name": "efidisk0", "bitmap": "use", "size": 528 << 10, "progress_timeout": 900},
                "drive-tpmstate0-backup": {
                    "name": "tpmstate0",
                    "bitmap": "new",
                    "size": 4 << 20,
                    "progress_timeout": 900,
                },
            },
        )
        self.assertEqual(run["secrets"], {"secret_key": "s"})
        self.assertEqual(drive_device("tpmstate0"), "drive-tpmstate0-backup")

    def test_fleecing_goes_to_the_storage_asked_for_or_of_the_vms_disks(self):
        storages = [
            {"storage": "local-zfs", "active": 1},
            {"storage": "local-lvm", "active": 1},
            {"storage": "nfs", "active": 0},
        ]
        self.assertEqual(fleecing_storage(storages, _disks()), "local-lvm")
        self.assertEqual(fleecing_storage(storages, [{"storage": "ceph"}]), "local-zfs")
        self.assertEqual(fleecing_storage(storages, _disks(), "local-zfs"), "local-zfs")
        with self.assertRaisesRegex(PveBackupError, "Fleecing storage nfs is not an active storage"):
            fleecing_storage(storages, _disks(), "nfs")
        with self.assertRaisesRegex(PveBackupError, "no active storage for VM disks"):
            fleecing_storage([], [])


class TaskLogTests(unittest.TestCase):
    def test_progress_counts_each_disk_by_its_size_and_the_log_says_what_happened(self):
        events: list[tuple] = []
        log = TaskLog(
            {"drive-scsi0": 300, "drive-efidisk0": 100},
            lambda stage, progress, message, **extra: events.append((progress, message, extra)),
        )
        for line in (
            "INFO: scsi0: dirty-bitmap status: OK (4.0 MiB of 5.0 GiB dirty)",
            "INFO: drive-scsi0: incremental backup to scsi0, bitmap reuse",
            "INFO: drive-scsi0: 50%",
            "INFO: drive-efidisk0: full backup efidisk0, 540672 bytes read, 4553 stored",
            "ERROR: drive-scsi1: the share went away",
            "INFO: nothing of ours",
        ):
            log.line(line)
        self.assertEqual(
            [(progress, message) for progress, message, _extra in events],
            [
                (15, "scsi0: dirty bitmap OK (4.0 MiB of 5.0 GiB dirty)"),
                (15, "drive-scsi0: incremental backup, PVE bitmap reuse"),
                (42, "drive-scsi0: 50%"),
                (60, "drive-efidisk0: full backup done, 528.0 KiB read, 4.4 KiB stored"),
                (60, "ERROR: drive-scsi1: the share went away"),
            ],
        )
        self.assertEqual(events[2][2], {"log_entry": False, "processed_bytes": 0, "transferred_bytes": 0})
        self.assertEqual(events[3][2], {"processed_bytes": 540672, "transferred_bytes": 4553})
        self.assertEqual(events[4][2], {"log_level": "error"})
        self.assertEqual(log.lines, 6)

    def test_each_report_says_what_was_read_and_stored_so_far(self):
        events: list[dict] = []
        log = TaskLog(
            {"drive-scsi0": 1000, "drive-scsi1": 400},
            lambda stage, progress, message, **extra: events.append(extra),
        )
        for line in (
            "INFO: drive-scsi0: full backup to scsi0, bitmap new",
            "INFO: drive-scsi0: 30%",
            "INFO: drive-scsi1: incremental backup to scsi1, bitmap reuse",
            "INFO: drive-scsi1: 50%",
            "INFO: drive-scsi1: incremental backup scsi1, 20 bytes read, 7 stored",
            "INFO: drive-scsi0: full backup scsi0, 990 bytes read, 300 stored",
        ):
            log.line(line)
        self.assertEqual(
            [(extra["processed_bytes"], extra["transferred_bytes"]) for extra in events],
            # A full disk whose data is unknown and an incremental disk, whose percent is of its dirty blocks, count
            # once they are done, with the provider's own figures.
            [(0, 0), (0, 0), (0, 0), (0, 0), (20, 7), (1010, 307)],
        )

    def _full_of_two_disks(self, **options) -> list[int]:
        events: list[dict] = []
        log = TaskLog(
            {"drive-scsi0": 3000, "drive-scsi1": 2000},
            lambda stage, progress, message, **extra: events.append(extra),
            **options,
        )
        for disk, read in (("scsi0", 970), ("scsi1", 1070)):
            log.line(f"INFO: drive-{disk}: full backup to {disk}, bitmap new")
            for percent in (10, 50, 90):
                log.line(f"INFO: drive-{disk}: {percent}%")
            log.line(f"INFO: drive-{disk}: full backup {disk}, {read} bytes read, {read // 3} stored")
        return [extra["processed_bytes"] for extra in events]

    def test_a_full_disk_whose_data_is_unknown_counts_once_it_is_done(self):
        # ABR-806: LVM-thin does not tell how much data a volume holds, and its size is no measure of it.
        read = self._full_of_two_disks()

        self.assertEqual(read, [0, 0, 0, 0, 970, 970, 970, 970, 970, 2040])

    def _full_with_folder(self, *steps: tuple[str, int]) -> list[int]:
        stored = {"bytes": 0}
        log = TaskLog({"drive-scsi0": 3 << 30, "drive-scsi1": 2 << 30}, lambda *a, **e: None, measure_stored=lambda: stored["bytes"])
        read = []
        for line, folder in steps:
            stored["bytes"] = folder
            log.line(f"INFO: drive-{line}")
            read.append(log.counters()["processed_bytes"])
        return read

    def test_a_full_disk_whose_data_is_unknown_counts_with_what_it_has_stored_so_far(self):
        mib = 1 << 20
        read = self._full_with_folder(
            ("scsi0: full backup to scsi0, bitmap new", 0),
            ("scsi0: 50%", 200 * mib),
            (f"scsi0: full backup scsi0, {970 * mib} bytes read, {400 * mib} stored", 400 * mib),
            ("scsi1: full backup to scsi1, bitmap new", 400 * mib),
            ("scsi1: 50%", 700 * mib),
            (f"scsi1: full backup scsi1, {1070 * mib} bytes read, {500 * mib} stored", 900 * mib),
        )

        overhead = 64 << 10
        self.assertEqual(
            read, [0, 198 * mib - overhead, 970 * mib, 970 * mib, (970 + 297) * mib - 2 * overhead, 2040 * mib]
        )

    def test_data_that_does_not_compress_counts_no_more_than_was_read(self):
        # What abr-nbd-tool stores of 100 MiB of random data with encryption: 104860650 bytes in a folder of 104865546.
        raw, stored, folder = 104857600, 104860650, 104865546
        read = self._full_with_folder(
            ("scsi0: full backup to scsi0, bitmap new", 0),
            ("scsi0: 99%", folder),
            (f"scsi0: full backup scsi0, {raw} bytes read, {stored} stored", folder),
            ("scsi1: full backup to scsi1, bitmap new", folder),
            ("scsi1: 99%", 2 * folder),
            (f"scsi1: full backup scsi1, {raw} bytes read, {stored} stored", 2 * folder),
        )

        self.assertEqual(read, sorted(read))
        self.assertEqual((read[2], read[-1]), (raw, 2 * raw))

    def test_a_full_disk_counts_its_percent_of_the_data_its_storage_says_it_holds(self):
        read = self._full_of_two_disks(held={"drive-scsi0": 1000, "drive-scsi1": 1100})

        self.assertEqual(read, [0, 100, 500, 900, 970, 970, 1080, 1520, 1960, 2040])

    def test_held_data_above_the_size_counts_as_the_size(self):
        log = TaskLog({"drive-scsi0": 1000}, lambda *args, **extra: None, held={"drive-scsi0": 5000})
        log.line("INFO: drive-scsi0: full backup to scsi0, bitmap new")
        log.line("INFO: drive-scsi0: 50%")

        self.assertEqual(log.counters()["processed_bytes"], 500)

    def test_what_is_stored_is_measured_in_the_sessions_folder_and_reported_between_lines(self):
        events: list[tuple] = []
        now = {"t": 0.0}
        stored = {"bytes": 0}
        log = TaskLog(
            {"drive-scsi0": 1000},
            lambda stage, progress, message, **extra: events.append((message, extra)),
            measure_stored=lambda: stored["bytes"],
            clock=lambda: now["t"],
        )
        log.line("INFO: drive-scsi0: full backup to scsi0, bitmap new")
        log.tick()  # too early
        stored["bytes"] = 120
        now["t"] = 6.0
        log.tick()
        now["t"] = 12.0
        log.tick()  # nothing moved: no report
        self.assertEqual(
            events,
            [
                ("drive-scsi0: full backup, PVE bitmap new", {"processed_bytes": 0, "transferred_bytes": 0}),
                (
                    "drive-scsi0: full backup, PVE bitmap new",
                    {"log_entry": False, "processed_bytes": 0, "transferred_bytes": 120},
                ),
            ],
        )

    def test_a_folder_that_cannot_be_read_falls_back_to_the_disks_that_are_done(self):
        def unreadable() -> int:
            raise OSError("stale file handle")

        events: list[dict] = []
        log = TaskLog(
            {"drive-scsi0": 1000},
            lambda stage, progress, message, **extra: events.append(extra),
            measure_stored=unreadable,
        )
        log.line("INFO: drive-scsi0: full backup scsi0, 990 bytes read, 300 stored")
        self.assertEqual(events[-1], {"processed_bytes": 990, "transferred_bytes": 300})


def _result(kinds: dict[str, tuple[str, str, str]], status: str = "ok") -> dict:
    disks = {}
    for drive, (requested, granted, kind) in kinds.items():
        disks[drive_device(drive)] = {
            "name": drive,
            "size": {"scsi0": 5 << 30, "efidisk0": 528 << 10, "tpmstate0": 4 << 20}[drive],
            "bitmap_requested": requested,
            "bitmap_granted": granted,
            "bitmap_name": "snapshot-access:abr",
            "kind": kind,
            "status": "ok",
            "tool": {"raw_data_size": 4096, "stored_data_size": 100, "sector_size": 512, "physical_sector_size": 4096},
        }
    return {
        "format": "abr-pve-result",
        "run_id": "task-1",
        "status": status,
        "error": None if status == "ok" else "backup of drive-scsi0 failed: the share went away",
        "warnings": [],
        "archive": "backup/9002/qemu-1795130093",
        "provider_version": "0.1.0",
        "guest_config": "name: web\n",
        "firewall_config": None,
        "disks": disks,
    }


class ResultTests(unittest.TestCase):
    def test_each_disk_entry_says_where_its_backup_is_and_whether_it_is_full(self):
        result = _result(
            {
                "scsi0": ("use", "reuse", "incremental"),
                "efidisk0": ("use", "reuse", "incremental"),
                "tpmstate0": ("new", "new", "full"),
            }
        )
        outputs = disk_outputs(result, _disks(), S3, "pve/web/task-1")
        self.assertEqual(
            [(o["drive"], o["store_mode"], o["abr_backup_name"]) for o in outputs],
            [
                ("scsi0", "incremental", "scsi0"),
                ("efidisk0", "incremental", "efidisk0"),
                ("tpmstate0", "full", "tpmstate0"),
            ],
        )
        self.assertEqual(
            {
                key: outputs[0][key]
                for key in (
                    "abr_path",
                    "storage_mode",
                    "change_id",
                    "previous_change_id",
                    "logical_bytes",
                    "stored_bytes",
                    "physical_sector_size",
                )
            },
            {
                "abr_path": "pve/web/task-1",
                "storage_mode": "s3",
                "change_id": "snapshot-access:abr",
                "previous_change_id": "snapshot-access:abr",
                "logical_bytes": 4096,
                "stored_bytes": 100,
                "physical_sector_size": 4096,
            },
        )
        self.assertEqual(outputs[2]["previous_change_id"], "")
        self.assertEqual(
            session_kind(outputs, True, "StandardIncremental"), ("Incremental", "StandardIncremental", True)
        )

    def test_a_session_whose_every_disk_is_full_is_a_full(self):
        outputs = [{"store_mode": "full"}, {"store_mode": "full"}]
        self.assertEqual(
            session_kind(outputs, True, "StandardIncremental"), ("ActiveFull", "IncrementalFallbackToFull", False)
        )
        self.assertEqual(session_kind(outputs, False, "FirstRun"), ("ActiveFull", "FirstRun", False))

    def test_a_disk_pve_did_not_back_up_fails_the_session(self):
        result = _result({"scsi0": ("use", "reuse", "incremental")})
        with self.assertRaisesRegex(
            PveBackupError, "Disk efidisk0 has no backup in the provider's result: PVE did not offer it"
        ):
            disk_outputs(result, _disks(), S3, "pve/web/task-1")

    def test_the_last_vzdump_run_of_a_vm_is_the_newest_that_succeeded(self):
        def task(task_id: str, finished: str, ok: bool, vmid: str = "9002") -> dict:
            return {
                "id": task_id,
                "hypervisor_id": "inv-1",
                "result": {"pve_run": {"vmid": vmid, "vzdump_ok": ok, "finished_at": finished}},
            }

        records = [
            task("a", "2026-11-20T01:00:00Z", True),
            task("b", "2026-11-20T03:00:00Z", False),
            task("c", "2026-11-20T02:00:00Z", True),
            task("d", "2026-11-20T04:00:00Z", True, "9003"),
        ]
        with patch.dict(TASKS, {record["id"]: record for record in records}, clear=True):
            self.assertEqual(last_vzdump_task("inv-1", "9002", "now"), "c")
            self.assertEqual(last_vzdump_task("inv-1", "9002", "c"), "a")
            self.assertIsNone(last_vzdump_task("inv-2", "9002", "now"))

    def test_a_session_that_failed_after_a_successful_vzdump_run_still_moved_the_bitmaps(self):
        from python.srv.core import task_pool

        run = {"vmid": "9002", "vzdump_ok": True, "finished_at": "2026-11-20T05:00:00Z", "upid": "UPID:n1:1:2:3:vzdump"}
        failed = {"message": "vzdump of VM 9002 on node n1 failed: the provider left no result file for this run"}
        task_pool._keep_backup_snapshot(failed, {"pve_run": run, "progress": 90})
        records = [
            {"id": "a", "hypervisor_id": "inv-1", "result": {"pve_run": {**run, "finished_at": "2026-11-20T01:00:00Z"}}},
            {"id": "lost", "hypervisor_id": "inv-1", "status": "failed", "result": failed},
        ]
        with patch.dict(TASKS, {record["id"]: record for record in records}, clear=True):
            self.assertEqual(last_vzdump_task("inv-1", "9002", "now"), "lost")


class UnseenRunTests(unittest.TestCase):
    """vzdump runs that may have moved a VM's bitmaps on since the run its chain rests on."""

    class Api:
        def __init__(self, listed: list[dict], statuses: dict | None = None) -> None:
            self.listed = listed
            self.statuses = statuses or {}
            self.asked: list[tuple[str, dict]] = []
            self.status_asked: list[str] = []

        def tasks(self, node, **filters):
            self.asked.append((node, filters))
            return [dict(entry) for entry in self.listed if entry["node"] == node]

        def task_status(self, upid):
            self.status_asked.append(upid)
            status = self.statuses[upid]
            if isinstance(status, Exception):
                raise status
            return status

    @staticmethod
    def upid(start: int, user: str = "abr@pve!altastor-inv1") -> str:
        return f"UPID:node1:{start:08X}:00000001:{0x6B000000 + start:08X}:vzdump:9002:{user}:"

    def listed(self, start: int, status: str | None, user: str = "abr@pve!altastor-inv1") -> dict:
        entry = {"upid": self.upid(start, user), "node": "node1", "status": status or "RUNNING"}
        if status:
            entry["endtime"] = 0x6B000000 + start + 60
        return entry

    def unseen(self, api, *runs: tuple[str, dict]) -> list[str]:
        records = [
            {"id": task_id, "hypervisor_id": "inv-1", "result": {"pve_run": {"vmid": "9002", "node": "node1", **run}}}
            for task_id, run in runs
        ]
        with patch.dict(TASKS, {record["id"]: record for record in records}, clear=True):
            return unseen_runs(api, "inv-1", "9002", "task-0", "task-now", "node1")

    def chained(self) -> tuple[str, dict]:
        return ("task-0", {"upid": self.upid(0), "vzdump_ok": True})

    def test_a_lost_run_that_ended_ok_or_still_runs_is_named_and_one_that_failed_is_not(self):
        api = self.Api(
            [self.listed(0, "OK"), self.listed(1, "OK"), self.listed(2, None), self.listed(3, "job errors")],
            {self.upid(2): {"status": "running"}},
        )
        found = self.unseen(
            api,
            self.chained(),
            ("task-1", {"upid": self.upid(1), "outcome": "unknown"}),
            ("task-2", {"upid": self.upid(2)}),
            ("task-3", {"upid": self.upid(3)}),
        )
        self.assertEqual(found, [f"{self.upid(1)} (ended OK)", f"{self.upid(2)} (still runs)"])
        self.assertEqual(
            api.asked,
            [("node1", {"vmid": "9002", "typefilter": "vzdump", "since": 0x6B000000, "source": "all", "limit": 500})],
        )
        self.assertEqual(api.status_asked, [self.upid(2)])

    def test_a_lost_run_that_pve_still_lists_as_running_after_its_end_is_named_by_how_it_ended(self):
        other = self.upid(5, "abr@pve!altastor-other")
        api = self.Api(
            [self.listed(0, "OK"), self.listed(1, None), self.listed(2, None), {**self.listed(5, None), "upid": other}],
            {
                self.upid(1): {"status": "stopped", "exitstatus": "OK"},
                self.upid(2): {"status": "stopped", "exitstatus": "job errors"},
                other: {"status": "stopped", "exitstatus": "WARNINGS: 1"},
            },
        )
        found = self.unseen(api, self.chained(), ("task-1", {"upid": self.upid(1)}), ("task-2", {"upid": self.upid(2)}))
        self.assertEqual(found, [f"{self.upid(1)} (ended OK)", f"{other} (ended OK, a run this server did not start)"])

    def test_a_listed_run_whose_status_pve_does_not_tell_fails_the_check(self):
        refused = PveApiError("GET /nodes/node1/tasks/x/status: Connection refused", status=595)
        api = self.Api([self.listed(0, "OK"), self.listed(1, None)], {self.upid(1): refused})
        with self.assertRaises(PveApiError):
            self.unseen(api, self.chained(), ("task-1", {"upid": self.upid(1)}))

    def test_a_lost_run_pve_no_longer_lists_is_asked_for_by_its_id(self):
        api = self.Api(
            [self.listed(0, "OK")],
            {
                self.upid(1): PveApiError("GET /nodes/node1/tasks/x/status: no such task", status=500),
                self.upid(2): {"status": "stopped", "exitstatus": "OK"},
                self.upid(3): {"status": "stopped", "exitstatus": "job errors"},
            },
        )
        found = self.unseen(
            api,
            self.chained(),
            ("task-1", {"upid": self.upid(1)}),
            ("task-2", {"upid": self.upid(2)}),
            ("task-3", {"upid": self.upid(3)}),
        )
        self.assertEqual(
            found,
            [
                f"{self.upid(1)} (PVE no longer tells how it ended: GET /nodes/node1/tasks/x/status: no such task)",
                f"{self.upid(2)} (ended OK)",
            ],
        )

    def test_on_its_own_storage_a_run_of_another_server_is_not_counted(self):
        api = self.Api([self.listed(0, "OK"), self.listed(5, "OK", user="abr@pve!altastor-other"), self.listed(6, "OK")])
        records = [("task-0", {"upid": self.upid(0), "vzdump_ok": True})]
        with patch.dict(TASKS, {
            task_id: {"id": task_id, "hypervisor_id": "inv-1", "result": {"pve_run": {"vmid": "9002", "node": "node1", **run}}}
            for task_id, run in records
        }, clear=True):
            found = unseen_runs(api, "inv-1", "9002", "task-0", "task-now", "node1", "abr@pve!altastor-inv1")
        self.assertEqual(found, [f"{self.upid(6)} (ended OK, a run this server did not start)"])

    def test_a_successful_run_of_an_altastor_token_the_server_never_recorded_is_named(self):
        api = self.Api(
            [
                self.listed(0, "OK"),
                self.listed(5, "OK", user="abr@pve!altastor-other"),
                self.listed(6, "OK", user="root@pam"),
                self.listed(8, "OK"),
            ]
        )
        found = self.unseen(api, self.chained(), ("task-8", {"upid": self.upid(8), "vzdump_ok": True}))
        other = self.upid(5, "abr@pve!altastor-other")
        self.assertEqual(found, [f"{other} (ended OK, a run this server did not start)"])

    def test_runs_before_the_chains_own_run_and_of_the_session_itself_are_not_counted(self):
        api = self.Api([self.listed(0, "OK"), self.listed(9, None)])
        older = ("task-old", {"upid": self.upid(0).replace(":6B000000:", ":6AFFFF00:")})
        self.assertEqual(self.unseen(api, self.chained(), older, ("task-now", {"upid": self.upid(9)})), [])

    def test_a_chain_whose_own_run_was_not_recorded_has_nothing_to_compare_with(self):
        api = self.Api([self.listed(1, "OK")])
        self.assertEqual(self.unseen(api, ("task-1", {"upid": self.upid(1)})), [])
        self.assertEqual(api.asked, [])


RESULT_FILE = "/run/abr/backup-9002.result.json"


class FakeShell:
    def __init__(self) -> None:
        self.address = "pve1.example.com"
        self.files: dict[str, bytes] = {}
        self.written: dict[str, dict] = {}
        self.removed: list[str] = []
        self.offered: dict[str, dict] = {}
        self.offers: list = []
        self.helper = FakeHelper(self)

    def make_directory(self, path, mode):
        self.files.setdefault(path + "/", b"")

    def write_file(self, path, data, mode=0o600):
        self.written[path] = json.loads(data)

    def read_file(self, path):
        return self.files.get(path)

    def remove_file(self, path):
        self.removed.append(path)
        return self.files.pop(path, None) is not None


class FakeApi:
    def __init__(self, cluster: "FakeCluster") -> None:
        self.cluster = cluster
        self.started: list[tuple[str, dict]] = []
        self.followed: list[dict] = []

    def get(self, path, **params):
        if path.startswith("/storage/"):
            # Reading one storage's config needs Datastore.Allocate, which abr-core's token does not have.
            raise PveApiError("Permission check failed", status=403, path=path)
        if path == "/storage":
            return [item for item in self.cluster.storage_configs if item.get("type") == params.get("type")]
        return list(self.cluster.storages)

    def tasks(self, node, **filters):
        self.cluster.task_queries.append(filters)
        return list(self.cluster.tasks)

    def task_log(self, upid, start=0, limit=None):
        return list(self.cluster.task_logs.get(upid, []))

    def task_status(self, upid):
        self.cluster.status_queries.append(upid)
        return dict(self.cluster.task_statuses.get(upid, {"status": "running"}))

    def start_task(self, path, **params):
        """The provider writes the result file once vzdump runs."""
        self.started.append((path, params))
        if self.cluster.result is not None:
            self.cluster.shell_.files[RESULT_FILE] = json.dumps(self.cluster.result).encode()
        return UPID

    def wait_task(self, upid, *, on_log, should_stop, stop=None, log_start=0, on_poll=None):
        """Passes the log on and, with a stop during the task, calls the caller's stop as wait_task does after a look at
        the task, until it is done or the task ends with the cluster's status."""
        self.followed.append({"upid": upid, "log_start": log_start})
        for line in self.cluster.log:
            on_log(line)
            if on_poll is not None:
                on_poll()
        if self.cluster.stop_during_task:
            self.cluster.stopped_by_task = should_stop()
            if self.cluster.stopped_by_task and stop is not None:
                for _ in range(self.cluster.stop_polls):
                    if stop():
                        break
        if self.cluster.lost is not None:
            raise self.cluster.lost
        return self.cluster.status

    def stop_task_once(self, upid):
        self.cluster.killed.append(upid)


class TaskStopTests(unittest.TestCase):
    """When a backup's task is stopped through PVE rather than through the provider."""

    class Api:
        def __init__(self) -> None:
            self.stopped: list[str] = []

        def stop_task_once(self, upid):
            self.stopped.append(upid)

    def setUp(self):
        self.now = 0.0
        self.api = self.Api()
        self.shell = FakeShell()
        self.messages: list[str] = []
        self.stop = TaskStop(
            self.api,
            self.shell,
            UPID,
            "9002",
            "task-1",
            lambda stage, progress, message: self.messages.append(message),
            clock=lambda: self.now,
        )

    def look(self, *lines: str, after: float = 0.0) -> bool:
        self.now += after
        for line in lines:
            self.stop.line(line)
        return self.stop()

    def test_the_provider_is_asked_once_and_given_its_time(self):
        self.assertFalse(self.look("INFO: Starting Backup of VM 9002 (qemu)"))
        self.assertFalse(self.look(after=pve_backup.PROVIDER_STOP_SECONDS - 1))
        self.assertEqual(self.shell.stops, [("backup-9002", "task-1")])
        self.assertEqual(self.api.stopped, [])
        self.assertTrue(self.look(after=1))
        self.assertEqual(self.api.stopped, [UPID])
        self.assertEqual(self.shell.stops, [("backup-9002", "task-1")])
        self.assertIn("the provider had not ended the backup 300 s after it was asked to", self.messages[-1])

    def test_no_kill_comes_while_the_guest_freezes_until_the_thaw_is_done(self):
        self.look("INFO: Starting Backup of VM 9002 (qemu)", FREEZE)
        self.assertFalse(self.look(after=pve_backup.PROVIDER_STOP_SECONDS + 10))
        self.assertFalse(self.look(THAW, after=1))
        self.assertTrue(self.look("INFO: resuming VM again", after=1))

    def test_a_freeze_that_takes_longer_than_pve_allows_is_killed(self):
        self.look("INFO: Starting Backup of VM 9002 (qemu)", FREEZE)
        self.assertTrue(self.look(after=pve_backup.FREEZE_STOP_SECONDS))

    def test_a_task_that_waits_for_vzdumps_global_lock_is_stopped_at_once(self):
        self.assertTrue(
            self.look("INFO: starting new backup job: vzdump 9002", "INFO: trying to get global lock - waiting...")
        )
        self.assertEqual(self.shell.stops, [("backup-9002", "task-1")])
        self.assertEqual(self.api.stopped, [UPID])

    def test_without_the_provider_the_task_is_stopped_through_pve_but_not_during_a_freeze(self):
        self.shell.stop_error = NodeHelperError("refused stop-run: unknown command stop-run")
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            self.assertFalse(self.look("INFO: Starting Backup of VM 9002 (qemu)", FREEZE))
        self.assertFalse(self.look(THAW))
        self.assertTrue(self.look("INFO: setting up snapshot-access for backup"))
        self.assertIn("the provider could not be asked to stop", self.messages[-1])


class FakeCluster:
    def __init__(self, result: dict | None, status: dict | None = None) -> None:
        self.access = PveAccess(
            host="pve1.example.com",
            token_id="abr@pve!altastor-inv1",
            token_secret="t",
            ssh_key="k",
            nodes=[{"name": "node1", "address": "pve1.example.com", "host_keys": []}],
        )
        self.result = result
        self.shell_ = FakeShell()
        self.api = FakeApi(self)
        self.log = ["INFO: drive-scsi0: 100%"]
        self.status = status or {"status": "stopped", "exitstatus": "OK"}
        self.stop_during_task = False
        self.stopped_by_task = None
        self.stop_polls = 1
        self.lost: Exception | None = None
        self.killed: list[str] = []
        self.state = "running"
        self.firewall = "fw-1"
        self.tasks: list[dict] = []
        self.task_queries: list[dict] = []
        self.task_logs: dict[str, list[str]] = {}
        self.task_statuses: dict[str, dict] = {}
        self.status_queries: list[str] = []
        self.storages: list[dict] = [{"storage": "local-lvm", "active": 1}]
        self.storage_configs: list[dict] = []
        self.cluster_name: str | None = "pve-lab"
        self.guest_questions: list[tuple] = []

    def vm_state(self, node, vmid):
        return self.state

    def firewall_digest(self, node, vmid):
        return self.firewall

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def locate_vm(self, vmid):
        return {"vmid": 9002, "node": "node1", "status": "running", "name": "web"}

    def vm_config(self, node, vmid):
        return dict(CONFIG)

    def shell(self, node):
        return self.shell_

    def reported_guest_network(self, node, vm_id, config, power_state):
        self.guest_questions.append((node, vm_id, power_state))
        return {"interfaces": [], "dns_servers": None, "missing": "agent_off"}

    def get_service_type(self):
        return "cluster" if self.cluster_name else "node"


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.task_root = self.folder / "web" / "task-1"
        HYPERVISORS["inv-1"] = {"id": "inv-1", "kind": "proxmox-ve", "name": "PVE-Cluster"}
        RESOURCES_BY_HV["inv-1"] = {("virtual_machine", "9002"): {"external_id": "9002", "name": "web", "payload": {}}}
        self.addCleanup(HYPERVISORS.clear)
        self.addCleanup(RESOURCES_BY_HV.clear)
        self.previous: dict | None = None
        self.discarded: list[tuple] = []
        self.progress: list[dict] = []
        for target, value in (
            ("_resolve_repository", lambda task: S3),
            ("_resolve_backup_storage_layout", lambda **kw: (self.folder, self.task_root, "pve/web/task-1")),
            (
                "_previous_manifest",
                lambda **kw: ({"id": "point-previous", "repository_id": "repo-s3"} if self.previous else None, self.previous),
            ),
            ("ensure_package", lambda shell, node, package, progress, warn=None: "0.1.0"),
            ("package_path", lambda: None),
            ("make_durable", lambda *args, **kw: None),
            ("_discard_session", lambda *args: self.discarded.append(args) or ([], "")),
            (
                "_stopped",
                lambda *args: self.discarded.append(args[1:]) or "Session stopped; what it wrote was discarded",
            ),
            ("last_vzdump_task", lambda *args: None),
            ("list_disk_tool_backups", lambda *args, **kw: set()),
        ):
            self.enterContext(patch.object(pve_backup, target, value))
        self.asked_bucket: list[dict] = []
        self.bucket_reply: S3Reply | None = None
        self.enterContext(
            patch(
                "python.srv.core.s3_diagnosis.ask_bucket",
                lambda config: self.asked_bucket.append(config) or self.bucket_reply,
            )
        )
        # The manifest goes into the repository through the disk tool, which these tests stand in for
        self.saved_manifests: list[tuple] = []
        self.enterContext(
            patch(
                "python.srv.services.session_manifests.save_metadata",
                lambda *args, **kw: self.saved_manifests.append(args),
            )
        )
        self.enterContext(patch("python.srv.services.session_manifests.apply_repository_immutability", lambda *a, **kw: None))
        self.enterContext(patch.dict("os.environ", ENV))

    def run_session(self, cluster: FakeCluster, parameters: dict | None = None, result: dict | None = None) -> dict:
        task = {
            "id": "task-1",
            "job_id": "job-1",
            "hypervisor_id": "inv-1",
            "resource_type": "virtual_machine",
            "resource_external_id": "9002",
            "parameters": parameters or {},
            "result": result or {},
        }
        with patch.object(pve_backup.PveNode, "from_record", return_value=cluster):
            return run_pve_backup(task, progress_callback=self.progress.append)

    def test_a_vm_without_disks_to_back_up_is_refused_with_the_reason(self):
        marked = "VM web (9002) has no disk vzdump backs up: each is marked backup=0"
        excluded = {"name": "web", "scsi1": CONFIG["scsi1"], "ide2": CONFIG["ide2"]}
        for config, parameters, message in (
            ({"lock": "create", "memory": "128"}, {}, "web (9002) is locked (create) by PVE and has no disks while it is"),
            (
                {"lock": "create", "memory": "128"},
                {"resolved_backup_type": "Incremental", "parent_point_id": "point-previous"},
                "web (9002) is locked (create) by PVE and has no disks while it is",
            ),
            (excluded, {}, marked),
            ({**excluded, "lock": "backup"}, {}, marked),
            ({"name": "web", "ide2": CONFIG["ide2"]}, {}, "VM web (9002) has no disks to back up"),
            ({"memory": "128"}, {}, "VM web (9002) has no disks to back up"),
        ):
            with self.subTest(config=config, parameters=parameters):
                cluster = FakeCluster(None)
                located = {"vmid": 9002, "node": "node1", "status": "stopped", "name": "VM 9002"}
                with patch.object(cluster, "vm_config", lambda node, vmid: dict(config)), patch.object(
                    cluster, "locate_vm", lambda vmid: located
                ), self.assertRaises(PveBackupError) as caught:
                    self.run_session(cluster, parameters)
                self.assertEqual(str(caught.exception), message)
                self.assertEqual(cluster.api.started, [])

    def test_a_first_backup_writes_the_run_file_starts_vzdump_and_registers_a_full(self):
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        outcome = self.run_session(cluster)
        run = cluster.shell_.written["/run/abr/backup-9002.json"]
        self.assertEqual(sorted(run["disks"]), ["drive-efidisk0", "drive-scsi0", "drive-tpmstate0-backup"])
        self.assertEqual((run["task_user"], run["repository"]["path"]), ("abr@pve!altastor-inv1", "pve/web/task-1"))
        self.assertEqual(run["options"]["fleecing_storage"], "local-lvm")
        self.assertNotIn("secrets", run)
        self.assertEqual(cluster.shell_.offered, {"backup-9002": {"secret_key": "s3-secret"}})
        self.assertTrue(cluster.shell_.offers[0].closed)
        path, params = cluster.api.started[0]
        self.assertEqual(path, "/nodes/node1/vzdump")
        self.assertEqual(
            params,
            {
                "vmid": "9002",
                "storage": "abr",
                "mode": "snapshot",
                "remove": False,
                "fleecing": "enabled=1,storage=local-lvm",
                "lockwait": 55,
                "notification-mode": "legacy-sendmail",
            },
        )
        self.assertEqual(
            (outcome["resolved_backup_type"], outcome["backup_mode"], outcome["hypervisor_kind"]),
            ("ActiveFull", "full", "proxmox-ve"),
        )
        self.assertEqual(outcome["pve_run"]["upid"], UPID)
        self.assertTrue(outcome["pve_run"]["vzdump_ok"])
        manifest = self._saved_manifest()
        self.assertEqual(
            (manifest["task_id"], manifest["vm_config"]["guest_config"], manifest["pve"]["archive"]),
            ("task-1", "name: web\n", "backup/9002/qemu-1795130093"),
        )
        self.assertEqual(cluster.guest_questions, [("node1", "9002", "running")])
        self.assertEqual(
            (manifest["vm_config"]["guest_network"]["missing"], manifest["vm_config"]["highly_available"]),
            ("agent_off", False),
        )
        self.assertEqual(
            sorted(cluster.shell_.removed),
            [
                "/run/abr/backup-9002.json",
                "/run/abr/backup-9002.json",
                "/run/abr/backup-9002.log",
                "/run/abr/backup-9002.log",
                "/run/abr/backup-9002.result.json",
                "/run/abr/backup-9002.result.json",
            ],
        )
        self.assertTrue(
            any(
                isinstance(update.get("pve_run"), dict) and update["pve_run"].get("upid") == UPID
                for update in self.progress
            )
        )
        self.assertEqual(self.discarded, [])

    def _full_cluster(self) -> FakeCluster:
        return FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )

    def test_the_node_checks_the_repository_with_its_secrets_before_the_run_file(self):
        cluster = self._full_cluster()
        with patch.object(pve_backup, "_resolve_encryption_settings", return_value=(1, "the-key")):
            outcome = self.run_session(cluster)
        repository, secrets = cluster.shell_.checked[0]
        self.assertEqual(repository, cluster.shell_.written["/run/abr/backup-9002.json"]["repository"])
        self.assertEqual(secrets, {"secret_key": "s3-secret"})
        self.assertEqual(cluster.shell_.offered["backup-9002"], {"secret_key": "s3-secret", "key": "the-key"})
        self.assertIn("Node node1 reaches repository S3", self.messages())
        self.assertFalse(any("repository" in warning for warning in outcome["warnings"]))

    def test_a_repository_the_node_cannot_reach_fails_the_session_before_vzdump(self):
        cluster = self._full_cluster()
        cluster.shell_.unreachable = "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000"
        with self.assertRaises(PveBackupError) as raised:
            self.run_session(cluster)
        self.assertEqual(
            str(raised.exception),
            "Node node1 cannot reach repository S3: S3 bucket 'backups' is not accessible at endpoint "
            "http://s3.example.com:9000",
        )
        self.assertEqual(cluster.api.started, [])
        self.assertEqual((cluster.shell_.written, cluster.shell_.offered), ({}, {}))
        self.assertEqual(len(self.discarded), 1)

    def test_a_host_account_the_file_server_refuses_is_named_with_the_fix_at_the_nodes_check(self):
        cluster = self._full_cluster()
        cluster.shell_.unreachable = "mounting //nas/backup failed: mount error(13): Permission denied"
        cause = (
            "the file server refuses the host account NAS\\abr-hosts (NT_STATUS_LOGON_FAILURE): give the repository the "
            "account's current password with abr repo edit --host-password"
        )
        with (
            patch.object(pve_backup.session_lock, "host_access_problem", return_value=cause) as diagnosed,
            self.assertRaises(PveBackupError) as raised,
        ):
            self.run_session(cluster)

        self.assertEqual(
            str(raised.exception),
            "Node node1 cannot reach repository S3: mounting //nas/backup failed: mount error(13): Permission denied. "
            f"The cause: {cause}",
        )
        diagnosed.assert_called_once_with(S3, self.task_root, writes=True)
        self.assertEqual(cluster.api.started, [])

    def test_a_node_check_that_passes_asks_the_file_server_nothing(self):
        with patch.object(pve_backup.session_lock, "host_access_problem") as diagnosed:
            self.run_session(self._full_cluster())

        diagnosed.assert_not_called()

    def test_a_key_the_s3_storage_refuses_is_named_with_the_fix_and_no_cleanup_of_what_was_never_written(self):
        cluster = self._full_cluster()
        cluster.shell_.unreachable = (
            "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: No response body.. Create the "
            "bucket or enable bucket auto-creation.; Failed to initialize backup manager!; failed to initialize 's3' "
            "backup storage at 'backups'"
        )
        self.bucket_reply = S3Reply(403, "InvalidAccessKeyId", "Your account is disabled; please contact your administrator.", "")

        def unreadable(*args, **kwargs):
            raise pve_backup.StorageToolError("InvalidAccessKeyId")

        with (
            patch.object(pve_backup, "list_disk_tool_backups", unreadable),
            self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING") as logs,
            self.assertRaises(PveBackupError) as raised,
        ):
            self.run_session(cluster)

        self.assertEqual(
            str(raised.exception),
            "Node node1 cannot use repository S3: The S3 server at http://s3.example.com:9000/ does not know the access "
            "key 'abr-dev'. Check the access key. If the key was changed on the S3 server, give the repository the "
            'current one: abr repo edit --name "S3" --access-key <key> --secret-key',
        )
        self.assertEqual(self.asked_bucket[0]["secret_key"], "s3-secret")
        self.assertIn("No response body", "\n".join(logs.output))
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(self.discarded[0][2], [])

    def test_a_wrong_secret_key_and_a_bucket_the_key_may_not_use_are_named_as_repo_verify_names_them(self):
        for reply, expected in (
            (
                S3Reply(403, "SignatureDoesNotMatch", "The request signature we calculated does not match", ""),
                (
                    "Node node1 cannot use repository S3: The S3 server at http://s3.example.com:9000/ rejected the "
                    "request signature: the secret key does not belong to the access key 'abr-dev'. Check the secret "
                    'key. If the key was changed on the S3 server, give the repository the current one: abr repo edit '
                    '--name "S3" --access-key <key> --secret-key'
                ),
            ),
            (
                S3Reply(403, "AccessDenied", "Access Denied.", ""),
                (
                    "Node node1 cannot use repository S3: The S3 server at http://s3.example.com:9000/ denied the "
                    "access key 'abr-dev' access to bucket 'backups'"
                ),
            ),
            (
                S3Reply(404, "NoSuchBucket", "The specified bucket does not exist", ""),
                "Node node1 cannot use repository S3: S3 bucket 'backups' does not exist at http://s3.example.com:9000/",
            ),
        ):
            with self.subTest(code=reply.code):
                cluster = self._full_cluster()
                cluster.shell_.unreachable = (
                    "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: No response body.. "
                    "Create the bucket or enable bucket auto-creation."
                )
                self.bucket_reply = reply
                with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"), self.assertRaises(PveBackupError) as raised:
                    self.run_session(cluster)
                self.assertTrue(str(raised.exception).startswith(expected), str(raised.exception))
                self.assertNotIn("Create the bucket or enable", str(raised.exception))

    def test_a_node_the_s3_storage_does_not_answer_is_named_as_before_without_asking_the_storage(self):
        cluster = self._full_cluster()
        cluster.shell_.unreachable = (
            "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: curlCode: 28, Timeout was "
            "reached. Create the bucket or enable bucket auto-creation."
        )
        with self.assertRaises(PveBackupError) as raised:
            self.run_session(cluster)
        self.assertEqual(
            str(raised.exception),
            "Node node1 cannot reach repository S3: S3 bucket 'backups' is not accessible at endpoint "
            "http://s3.example.com:9000: curlCode: 28, Timeout was reached.",
        )
        self.assertEqual(self.asked_bucket, [])

    def test_a_storage_the_server_uses_keeps_what_the_node_got(self):
        cluster = self._full_cluster()
        cluster.shell_.unreachable = "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: No response body."
        self.bucket_reply = S3Reply(200, "", "", "us-east-1")
        with self.assertRaises(PveBackupError) as raised:
            self.run_session(cluster)
        self.assertEqual(
            str(raised.exception),
            "Node node1 cannot reach repository S3: S3 bucket 'backups' is not accessible at endpoint "
            "http://s3.example.com:9000: No response body.",
        )
        self.assertEqual(len(self.asked_bucket), 1)

    def test_a_helper_too_old_to_check_lets_the_backup_go_on_with_a_warning(self):
        cluster = self._full_cluster()
        cluster.shell_.unreachable = NodeHelperUnsupported("The node helper on pve1 is too old to check a repository")
        outcome = self.run_session(cluster)
        self.assertEqual(len(cluster.api.started), 1)
        self.assertIn(
            "The node helper on pve1 is too old to check a repository; the run goes on without checking that node "
            "node1 reaches repository S3",
            outcome["warnings"],
        )

    def test_an_incremental_keeps_the_bitmaps_and_the_tpm_state_is_full_within_it(self):
        self.previous = {
            "task_id": "task-0",
            "disks": [
                {"drive": "scsi0", "capacity_bytes": 5 << 30},
                {"drive": "efidisk0", "capacity_bytes": 528 << 10},
                {"drive": "tpmstate0", "capacity_bytes": 4 << 20},
            ],
        }
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("use", "reuse", "incremental"),
                    "efidisk0": ("use", "reuse", "incremental"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        outcome = self.run_session(
            cluster, {"resolved_backup_type": "Incremental", "resolved_backup_reason": "StandardIncremental"}
        )
        run = cluster.shell_.written["/run/abr/backup-9002.json"]
        self.assertEqual(
            {device: disk["bitmap"] for device, disk in run["disks"].items()},
            {"drive-scsi0": "use", "drive-efidisk0": "use", "drive-tpmstate0-backup": "new"},
        )
        self.assertEqual((outcome["resolved_backup_type"], outcome["backup_mode"]), ("Incremental", "incremental"))
        self.assertEqual([disk["store_mode"] for disk in outcome["disks"]], ["incremental", "incremental", "full"])

    def test_lost_bitmaps_make_the_session_a_full_and_say_why(self):
        self.previous = {
            "task_id": "task-0",
            "disks": [
                {"drive": "scsi0", "capacity_bytes": 5 << 30},
                {"drive": "efidisk0", "capacity_bytes": 528 << 10},
            ],
        }
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("use", "new", "full"),
                    "efidisk0": ("use", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        self.assertEqual(
            (outcome["resolved_backup_type"], outcome["resolved_backup_reason"]),
            ("ActiveFull", "IncrementalFallbackToFull"),
        )
        self.assertTrue(
            any("no longer had the dirty bitmap of scsi0, efidisk0" in warning for warning in outcome["warnings"])
        )

    def test_bitmaps_another_chain_moved_on_make_every_disk_new(self):
        self.previous = {"task_id": "task-0", "disks": [{"drive": "scsi0", "capacity_bytes": 5 << 30}]}
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        with patch.object(pve_backup, "last_vzdump_task", lambda *args: "task-of-another-job"):
            self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        run = cluster.shell_.written["/run/abr/backup-9002.json"]
        self.assertEqual({disk["bitmap"] for disk in run["disks"].values()}, {"new"})

    def all_new(self) -> FakeCluster:
        self.previous = {"task_id": "task-0", "disks": [{"drive": "scsi0", "capacity_bytes": 5 << 30}]}
        return FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )

    def test_runs_the_server_did_not_see_end_make_every_disk_new_and_are_named(self):
        cluster = self.all_new()
        lost = f"{UPID} (ended OK)"
        with patch.object(pve_backup, "unseen_runs", lambda *args: [lost]):
            outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        run = cluster.shell_.written["/run/abr/backup-9002.json"]
        self.assertEqual({disk["bitmap"] for disk in run["disks"].values()}, {"new"})
        self.assertIn(
            f"The dirty bitmaps of VM web may have moved on with vzdump runs this server did not see end: {lost}. So "
            "every disk is backed up in full",
            outcome["warnings"],
        )

    def test_runs_that_cannot_be_checked_make_every_disk_new_and_say_why(self):
        cluster = self.all_new()

        def refused(*args):
            raise PveApiError("GET /nodes/node1/tasks: Service Unavailable", status=503)

        with patch.object(pve_backup, "unseen_runs", refused):
            outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        run = cluster.shell_.written["/run/abr/backup-9002.json"]
        self.assertEqual({disk["bitmap"] for disk in run["disks"].values()}, {"new"})
        self.assertTrue(
            any("could not be checked against the vzdump runs of the VM since this chain's last one" in warning
                for warning in outcome["warnings"])
        )

    def test_a_catalog_that_does_not_answer_makes_every_disk_new_and_the_backup_goes_on(self):
        def away(*args):
            raise ServerSelectionTimeoutError("refused")

        for lookup in ("last_vzdump_task", "unseen_runs"):
            cluster = self.all_new()
            with self.subTest(lookup=lookup), patch.object(pve_backup, lookup, away):
                outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
                run = cluster.shell_.written["/run/abr/backup-9002.json"]
                self.assertEqual({disk["bitmap"] for disk in run["disks"].values()}, {"new"})
                self.assertIn(
                    "The dirty bitmaps of VM web could not be checked against the earlier sessions of the VM: the "
                    "catalog database did not answer. So every disk is backed up in full",
                    outcome["warnings"],
                )

    def test_without_unseen_runs_an_incremental_keeps_its_bitmaps(self):
        self.previous = {"task_id": "task-0", "disks": [{"drive": "scsi0", "capacity_bytes": 5 << 30}]}
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("use", "reuse", "incremental"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        with patch.object(pve_backup, "unseen_runs", lambda *args: []):
            self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        run = cluster.shell_.written["/run/abr/backup-9002.json"]
        self.assertEqual(run["disks"]["drive-scsi0"]["bitmap"], "use")

    def test_a_vzdump_run_of_the_vm_that_still_runs_is_named_and_its_run_file_left_alone(self):
        cluster = FakeCluster(_result({"scsi0": ("new", "new", "full")}))
        other = UPID.replace("0004B3A2", "0004B3A1")
        cluster.tasks = [{"upid": other, "status": "RUNNING"}]
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "ERROR"):
            pattern = f"vzdump task {re.escape(other)} of VM web \\(9002\\) still runs on node node1"
            with self.assertRaisesRegex(PveBackupError, pattern):
                self.run_session(cluster)
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.shell_.written, {})
        self.assertIn({"vmid": "9002", "typefilter": "vzdump", "source": "active"}, cluster.task_queries)
        self.assertEqual(cluster.status_queries, [other])

    def test_a_vzdump_run_of_the_vm_that_pve_still_lists_as_running_after_its_end_does_not_stop_the_backup(self):
        cluster = FakeCluster(self.full_result())
        other = UPID.replace("0004B3A2", "0004B3A1")
        cluster.tasks = [{"upid": other, "status": "RUNNING"}]
        cluster.task_statuses[other] = {"status": "stopped", "exitstatus": "OK"}
        outcome = self.run_session(cluster)
        self.assertEqual(outcome["resolved_backup_type"], "ActiveFull")
        self.assertEqual(len(cluster.api.started), 1)
        self.assertEqual(cluster.status_queries, [other])

    def test_vzdump_waits_for_the_nodes_lock_less_than_the_run_file_lives(self):
        for minutes, wait in (("60", 55), ("240", 235), ("3", 2), ("1", 1)):
            with patch.dict("os.environ", {"ALTASTOR_PVE_RUN_FILE_MINUTES": minutes}):
                self.assertEqual(pve_backup.lock_wait_minutes(), wait)

    def test_a_backup_that_waited_too_long_for_the_nodes_lock_names_the_backup_that_held_it(self):
        timeout = "can't acquire lock '/var/run/vzdump.lock' - got timeout"
        cluster = FakeCluster(None, {"status": "stopped", "exitstatus": timeout})
        cluster.log = ["INFO: trying to get global lock - waiting...", f"ERROR: {timeout}", f"TASK ERROR: {timeout}"]
        job = "UPID:node1:0000AA01:01C9F3E0:691F0A00:vzdump::root@pam:"
        cluster.tasks = [{"upid": job, "status": "RUNNING"}]
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "ERROR"):
            with self.assertRaises(PveBackupError) as raised:
                self.run_session(cluster)
        self.assertIn(
            f"vzdump of VM 9002 on node node1 waited 55 minutes for the node's backup lock, which vzdump task {job} of "
            "root@pam held, and gave up: Proxmox VE allows one VM backup at a time on a node",
            str(raised.exception),
        )

    def lock_wait_cluster(self) -> FakeCluster:
        cluster = FakeCluster(self.full_result())
        cluster.log = [
            "INFO: starting new backup job: vzdump 9002",
            "INFO: trying to get global lock - waiting...",
            "INFO: got global lock",
            "INFO: drive-scsi0: 100%",
        ]
        return cluster

    def test_a_backup_waiting_for_the_nodes_lock_says_whose_backup_holds_it_and_when_it_goes_on(self):
        cluster = self.lock_wait_cluster()
        job = "UPID:node1:0000AA01:01C9F3E0:691F0A00:vzdump::root@pam:"
        cluster.tasks = [{"upid": job, "status": "RUNNING"}]
        self.run_session(cluster)
        messages = self.messages()
        self.assertIn(
            f"vzdump of VM 9002 waits for the backup lock of node node1, which vzdump task {job} of root@pam holds: "
            "Proxmox VE allows one VM backup at a time on a node. It goes on once that backup has ended, and gives up "
            "after 55 minutes",
            messages,
        )
        self.assertRegex(messages, r"vzdump of VM 9002 got the backup lock of node node1 after \d+ s and goes on")
        self.assertLess(messages.index("waits for the backup lock"), messages.index("got the backup lock"))
        self.assertEqual(messages.count("waits for the backup lock"), 1)

    def test_a_backup_waiting_for_the_nodes_lock_does_not_name_a_backup_that_has_ended(self):
        cluster = self.lock_wait_cluster()
        ended = "UPID:node1:0000AA01:01C9F3E0:691F0A00:vzdump:9001:root@pam:"
        job = ended.replace("AA01", "AA02")
        cluster.tasks = [{"upid": ended, "status": "RUNNING"}, {"upid": job, "status": "RUNNING"}]
        cluster.task_statuses[ended] = {"status": "stopped", "exitstatus": "OK"}
        self.run_session(cluster)
        self.assertIn(f"which vzdump task {job} of root@pam holds", self.messages())
        self.assertNotIn(ended, self.messages())

    def test_a_backup_that_got_the_lock_at_once_says_nothing_of_it(self):
        cluster = FakeCluster(self.full_result())
        cluster.log = ["INFO: starting new backup job: vzdump 9002", "INFO: got global lock", "INFO: drive-scsi0: 100%"]
        self.run_session(cluster)
        self.assertNotIn("backup lock", self.messages())
        self.assertNotIn({"typefilter": "vzdump", "source": "active"}, cluster.task_queries)

    def test_a_backup_waiting_for_the_lock_of_a_node_whose_tasks_cannot_be_listed_names_another_backup(self):
        cluster = self.lock_wait_cluster()
        listed = cluster.api.tasks

        def tasks(node, **filters):
            if "vmid" not in filters:
                raise PveApiError("Permission check failed", status=403, path="/nodes/node1/tasks")
            return listed(node, **filters)

        cluster.api.tasks = tasks
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING") as logged:
            self.run_session(cluster)
        self.assertIn("which another backup holds", self.messages())
        self.assertIn("Could not list the vzdump tasks of node node1", "\n".join(logged.output))

    def test_a_backup_followed_again_tells_only_a_lock_wait_that_still_runs(self):
        waiting = ["INFO: starting new backup job: vzdump 9002", "INFO: trying to get global lock - waiting..."]
        over = [*waiting, "INFO: got global lock", "INFO: Starting Backup of VM 9002 (qemu)"]
        for early, log_lines, waits in (
            (waiting, 0, True),
            (waiting, 2, True),
            (over, 0, False),
            (over, 4, False),
            (["INFO: starting new backup job: vzdump 9002"], 0, False),
        ):
            with self.subTest(early=early, log_lines=log_lines):
                self.progress.clear()
                cluster = FakeCluster(self.full_result())
                cluster.log = [*over[log_lines:], "INFO: drive-scsi0: 100%"] if waits or early is over else []
                cluster.task_logs[UPID] = early
                cluster.shell_.files[RESULT_FILE] = json.dumps(cluster.result).encode()
                run = {"upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", "log_lines": log_lines}
                with patch.object(pve_backup, "_task_started_at", side_effect=lambda upid: time.time() - 75):
                    self.run_session(cluster, result={"pve_run": run})
                messages = self.messages()
                self.assertEqual(messages.count("waits for the backup lock"), int(waits))
                if waits:
                    self.assertIn("vzdump of VM 9002 got the backup lock of node node1 after 75 s and goes on", messages)
                else:
                    self.assertNotIn("got the backup lock", messages)

    def test_a_backup_followed_again_whose_log_cannot_be_read_tells_the_wait_from_the_lines_it_follows(self):
        cluster = self.lock_wait_cluster()
        cluster.shell_.files[RESULT_FILE] = json.dumps(cluster.result).encode()

        def task_log(upid, start=0, limit=None):
            raise PveApiError("Connection refused", status=595, path="/nodes/node1/tasks")

        cluster.api.task_log = task_log
        run = {"upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", "log_lines": 0}
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING") as logged:
            self.run_session(cluster, result={"pve_run": run})
        self.assertIn("Could not read the start of vzdump task", "\n".join(logged.output))
        self.assertIn("waits for the backup lock", self.messages())

    def test_the_wait_for_the_lock_is_told_in_seconds_and_then_in_minutes(self):
        for seconds, said in ((0, "0 s"), (119.9, "119 s"), (120, "2 min"), (3599, "59 min")):
            with self.subTest(seconds=seconds):
                self.assertEqual(
                    pve_backup.lock_got_message("9002", "node1", seconds),
                    f"vzdump of VM 9002 got the backup lock of node node1 after {said} and goes on",
                )

    def test_the_lock_is_held_by_the_other_running_vzdump_tasks_of_the_node(self):
        job = "UPID:node1:0000AA01:01C9F3E0:691F0A00:vzdump::root@pam:"
        api = UnseenRunTests.Api(
            [
                {"node": "node1", "upid": job, "status": "RUNNING"},
                {"node": "node1", "upid": UPID, "status": "RUNNING"},
                {"node": "node1", "upid": job.replace("AA01", "AA02"), "status": "OK"},
            ]
        )
        api.statuses[job] = {"status": "running"}
        self.assertEqual(pve_backup.lock_holders(api, "node1", UPID), [f"{job} of root@pam"])
        self.assertEqual(api.asked, [("node1", {"typefilter": "vzdump", "source": "active"})])
        api.statuses[job] = {"status": "stopped", "exitstatus": "OK"}
        self.assertEqual(pve_backup.lock_holders(api, "node1", UPID), [])

    @staticmethod
    def full_result() -> dict:
        return _result(
            {"scsi0": ("new", "new", "full"), "efidisk0": ("new", "new", "full"), "tpmstate0": ("new", "new", "full")}
        )

    def test_an_inventory_on_the_shared_storage_moves_to_its_own_and_names_its_run_files_after_it(self):
        cluster = FakeCluster(self.full_result())
        cluster.shell_.own_storages = True
        cluster.result["storage"] = "abr-inv1"
        original = cluster.api.start_task

        def start_task(path, **params):
            upid = original(path, **params)
            # The provider names its result file after its storage.
            cluster.shell_.files["/run/abr/backup-9002-abr-inv1.result.json"] = cluster.shell_.files.pop(RESULT_FILE)
            return upid

        cluster.api.start_task = start_task
        outcome = self.run_session(cluster)
        self.assertEqual(cluster.shell_.storages_added, ["abr-inv1"])
        self.assertEqual(HYPERVISORS["inv-1"]["metadata"]["pve"]["storage"], "abr-inv1")
        run = cluster.shell_.written["/run/abr/backup-9002-abr-inv1.json"]
        self.assertEqual(run["storage"], "abr-inv1")
        self.assertEqual(cluster.api.started[0][1]["storage"], "abr-inv1")
        self.assertIn("/run/abr/backup-9002-abr-inv1.result.json", cluster.shell_.removed)
        runs = [entry["pve_run"] for entry in self.progress if "pve_run" in entry]
        self.assertEqual({run["storage"] for run in runs}, {"abr-inv1"})
        self.assertTrue(any("now backs up to its own storage abr-inv1, not the shared abr" in entry.get("message", "")
                            for entry in self.progress))
        self.assertEqual(outcome["resolved_backup_type"], "ActiveFull")
        self.assertEqual(outcome["pve"]["storage"], "abr-inv1")

    def test_the_first_backup_to_its_own_storage_is_a_full_that_says_why(self):
        self.previous = {"task_id": "task-0", "pve": {"task_id": "task-0", "storage": "abr"},
                         "disks": [{"drive": "scsi0", "capacity_bytes": 5 << 30}]}
        cluster = FakeCluster(self.full_result())
        cluster.access.storage = "abr-inv1"
        cluster.result["storage"] = "abr-inv1"
        original = cluster.api.start_task

        def start_task(path, **params):
            upid = original(path, **params)
            cluster.shell_.files["/run/abr/backup-9002-abr-inv1.result.json"] = cluster.shell_.files.pop(RESULT_FILE)
            return upid

        cluster.api.start_task = start_task
        outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        run = cluster.shell_.written["/run/abr/backup-9002-abr-inv1.json"]
        self.assertEqual({disk["bitmap"] for disk in run["disks"].values()}, {"new"})
        self.assertTrue(any(
            "The previous backup of web went to the storage abr, and PVE keeps a VM's dirty bitmaps per storage: "
            "this first backup to abr-inv1 is a full" in entry.get("message", "") for entry in self.progress))
        self.assertFalse(any("no longer had the dirty bitmap" in warning for warning in outcome["warnings"]))

    def test_a_point_of_an_earlier_version_counts_as_one_on_the_shared_storage(self):
        self.previous = {"task_id": "task-0", "pve": {"task_id": "task-0"},
                         "disks": [{"drive": "scsi0", "capacity_bytes": 5 << 30}]}
        cluster = FakeCluster(_result({"scsi0": ("use", "reuse", "incremental"), "efidisk0": ("new", "new", "full"),
                                       "tpmstate0": ("new", "new", "full")}))
        with patch.object(pve_backup, "unseen_runs", lambda *args: []):
            outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        run = cluster.shell_.written["/run/abr/backup-9002.json"]
        self.assertEqual(run["disks"]["drive-scsi0"]["bitmap"], "use")
        self.assertEqual(outcome["pve"]["storage"], "abr")

    def test_an_older_helper_leaves_the_inventory_on_the_shared_storage(self):
        cluster = FakeCluster(self.full_result())
        self.run_session(cluster)
        self.assertIn("/run/abr/backup-9002.json", cluster.shell_.written)
        self.assertNotIn("metadata", HYPERVISORS["inv-1"])

    def test_on_its_own_storage_only_the_servers_own_runs_count(self):
        other = UPID.replace("altastor-inv1", "altastor-other")
        listed = [{"node": "node1", "upid": other, "status": "RUNNING"}]
        api = UnseenRunTests.Api(listed, {other: {"status": "running"}})
        self.assertEqual(pve_backup.running_vzdump(api, "node1", "9002"), other)
        self.assertEqual(pve_backup.running_vzdump(api, "node1", "9002", "abr@pve!altastor-inv1"), "")
        self.assertEqual(api.status_asked, [other])

    def test_a_run_that_pve_lists_as_running_counts_only_while_its_own_status_says_so(self):
        api = UnseenRunTests.Api([{"node": "node1", "upid": UPID, "status": "RUNNING"}], {UPID: {"status": "running"}})
        self.assertEqual(pve_backup.running_vzdump(api, "node1", "9002"), UPID)
        for exit_status in ("OK", "job errors", "unexpected status"):
            api.statuses[UPID] = {"status": "stopped", "exitstatus": exit_status}
            self.assertEqual(pve_backup.running_vzdump(api, "node1", "9002"), "")
        api.statuses[UPID] = PveApiError("GET /nodes/node1/tasks/x/status: Connection refused", status=595)
        with self.assertRaises(PveApiError):
            pve_backup.running_vzdump(api, "node1", "9002")

    def test_a_session_that_lost_its_task_asks_the_provider_to_end_it_and_records_its_end_unknown(self):
        cluster = FakeCluster(_result({"scsi0": ("new", "new", "full")}))
        cluster.lost = PveTaskLost(
            f"Lost the PVE API while following task {UPID} for 900s: GET /nodes/node1/tasks: Connection refused",
            upid=UPID,
            status=595,
        )
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "ERROR"):
            with self.assertRaises(PveBackupError) as raised:
                self.run_session(cluster)
        self.assertIn(
            f"vzdump task {UPID} may still run on node node1: the provider was asked to end it; the next backup of the "
            "VM checks how it ended before it uses the dirty bitmaps",
            str(raised.exception),
        )
        self.assertEqual(cluster.shell_.stops, [("backup-9002", "task-1")])
        runs = [entry["pve_run"] for entry in self.progress if "pve_run" in entry]
        self.assertEqual((runs[-1]["upid"], runs[-1]["outcome"]), (UPID, "unknown"))
        self.assertNotIn("vzdump_ok", runs[-1])
        self.assertEqual(len(self.discarded), 1)

    def test_a_session_that_lost_its_task_and_cannot_reach_the_provider_says_so(self):
        cluster = FakeCluster(_result({"scsi0": ("new", "new", "full")}))
        cluster.shell_.stop_error = NodeHelperError("ssh: connection refused")
        cluster.lost = PveTaskLost(f"Lost the PVE API while following task {UPID} for 900s", upid=UPID)
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            with self.assertRaisesRegex(PveBackupError, "the provider could not be asked to end it"):
                self.run_session(cluster)

    def test_a_failed_vzdump_run_says_why_and_discards_the_session(self):
        cluster = FakeCluster(
            _result({"scsi0": ("new", "new", "full")}, status="error"),
            {"status": "stopped", "exitstatus": "job errors"},
        )
        cluster.log = [
            "ERROR: Backup of VM 9002 failed - backup of drive-scsi0 failed: the share went away",
            "TASK ERROR: job errors",
        ]
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "ERROR"):
            with self.assertRaisesRegex(PveBackupError, r"failed: backup of drive-scsi0 failed: the share went away$"):
                self.run_session(cluster)
        self.assertEqual(len(self.discarded), 1)
        self.assertIn("/run/abr/backup-9002.result.json", cluster.shell_.removed)

    def failed_disk_cluster(self) -> FakeCluster:
        """A run whose disk scsi0 failed while efidisk0 ran beside it and tpmstate0 waited."""
        result = _result(
            {
                "scsi0": ("new", "new", "full"),
                "efidisk0": ("new", "new", "full"),
                "tpmstate0": ("new", "new", "full"),
            },
            status="error",
        )
        result["error"] = "backup of drive-scsi0 failed: abr-nbd-tool was ended by SIGKILL"
        for device, error, stopped_by in (
            ("drive-scsi0", "abr-nbd-tool was ended by SIGKILL", None),
            ("drive-efidisk0", "stopped, since drive-scsi0 failed", "drive-scsi0"),
            ("drive-tpmstate0-backup", "not started, since drive-scsi0 failed", "drive-scsi0"),
        ):
            result["disks"][device].update(status="error", error=error, stopped_by=stopped_by, tool=None)
        cluster = FakeCluster(result, {"status": "stopped", "exitstatus": "job errors"})
        cluster.log = ["INFO: drive-scsi0: full backup to scsi0, bitmap new", "INFO: drive-scsi0: 50%"]
        return cluster

    def test_the_disks_stopped_because_another_failed_are_warnings_and_not_the_failure(self):
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            with self.assertRaisesRegex(
                PveBackupError, r"failed: backup of drive-scsi0 failed: abr-nbd-tool was ended by SIGKILL$"
            ):
                self.run_session(self.failed_disk_cluster())
        warned = [update for update in self.progress if update.get("log_level") == "warn"]
        self.assertEqual(
            [update["warning"] for update in warned],
            [
                {"code": "disk_stopped", "message": message, "vm_name": "web"}
                for message in (
                    "drive-efidisk0 was not backed up: stopped, since drive-scsi0 failed",
                    "drive-tpmstate0-backup was not backed up: not started, since drive-scsi0 failed",
                )
            ],
        )
        reached = next(update["progress"] for update in self.progress if update.get("message") == "drive-scsi0: 50%")
        self.assertEqual({update["progress"] for update in warned}, {reached})

    def test_a_node_helper_of_another_build_is_a_warning_of_the_session(self):
        mismatch = "Node pve1 has abr-pve-backup 0.1.0, but the node helper ... is 0.2.0, of another build"

        def ensuring(shell, node, package, progress, warn=None):
            warn(mismatch)
            return "0.1.0"

        disks = {disk: ("new", "new", "full") for disk in ("scsi0", "efidisk0", "tpmstate0")}
        cluster = FakeCluster(_result(disks))
        with (
            patch.object(pve_backup, "ensure_package", ensuring),
            self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"),
        ):
            outcome = self.run_session(cluster)
        # The first warning of the session, before the run: the VM's own, such as a crash consistent backup, follow.
        warned = [update for update in self.progress if update.get("log_level") == "warn"]
        self.assertEqual(warned[0]["warning"], {"code": "helper_mismatch", "message": mismatch, "vm_name": "web"})
        self.assertEqual(warned[0]["stage"], "prepare")
        self.assertEqual(outcome["warnings"][0], mismatch)
        self.assertIn("/run/abr/backup-9002.json", cluster.shell_.written)

    def test_a_stopped_session_does_not_warn_of_its_disks(self):
        cluster = self.failed_disk_cluster()
        cluster.stop_during_task = True
        with self.stop_while_vzdump_runs(cluster):
            with self.assertRaises(TaskStopRequested):
                self.run_session(cluster)
        self.assertNotIn("was not backed up", self.messages())

    def test_a_run_that_lost_the_s3_endpoint_names_it_drops_the_removal_advice_and_names_what_stays(self):
        cluster = FakeCluster(
            _result({"scsi0": ("new", "new", "full")}, status="error"),
            {"status": "stopped", "exitstatus": "job errors"},
        )
        cluster.result["error"] = (
            "backup of drive-scsi0 failed: Error aborting multipart upload: curlCode: 28, Timeout was reached; "
            "Failed to remove the partial backup 'scsi0', it has to be deleted manually!"
        )
        with (
            patch.object(pve_backup, "_discard_session", lambda *args: self.discarded.append(args) or (["scsi0"], "")),
            self.assertLogs("python.srv.plugins.pve.pve_backup", "ERROR"),
            self.assertRaises(PveBackupError) as raised,
        ):
            self.run_session(cluster)
        self.assertEqual(
            str(raised.exception),
            "node1 lost the connection to the S3 storage http://s3.example.com:9000 (bucket backups) while writing "
            "scsi0: vzdump of VM 9002 on node node1 failed: backup of drive-scsi0 failed: Error aborting multipart "
            "upload: curlCode: 28, Timeout was reached. AltaStor could not remove scsi0 that this run wrote in "
            "pve/web/task-1: delete it with an S3 client, for example aws s3 rm --recursive --endpoint-url "
            "http://s3.example.com:9000 s3://backups/pve/web/task-1/",
        )

    def test_a_provider_that_left_no_result_fails_the_session(self):
        cluster = FakeCluster(None)
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "ERROR"):
            with self.assertRaisesRegex(PveBackupError, "the provider left no result file for this run"):
                self.run_session(cluster)

    def stop_while_vzdump_runs(self, cluster: FakeCluster):
        """The stop of the session comes once its vzdump task has started."""
        return patch.object(pve_backup, "cancel_requested", lambda _session_id: bool(cluster.api.started))

    def test_a_session_stopped_before_vzdump_started_starts_no_run(self):
        cluster = FakeCluster(_result({"scsi0": ("new", "new", "full")}))
        with patch.object(pve_backup, "cancel_requested", return_value=True):
            with self.assertRaises(TaskStopRequested):
                self.run_session(cluster)
        self.assertEqual(cluster.api.started, [])

    def test_a_stop_stops_the_task_and_discards_the_session(self):
        cluster = FakeCluster(
            _result({"scsi0": ("new", "new", "full")}, status="error"),
            {"status": "stopped", "exitstatus": "interrupted by signal"},
        )
        cluster.stop_during_task = True
        with self.stop_while_vzdump_runs(cluster):
            with self.assertRaisesRegex(TaskStopRequested, "Session stopped; what it wrote was discarded"):
                self.run_session(cluster)
        self.assertTrue(cluster.stopped_by_task)
        self.assertEqual(len(self.discarded), 1)

    def test_a_stop_asks_the_provider_and_vzdumps_own_error_path_ends_the_task(self):
        cluster = FakeCluster(
            _result({"scsi0": ("new", "new", "full")}, status="error"),
            {"status": "stopped", "exitstatus": "job errors"},
        )
        cluster.log = [
            "INFO: Starting Backup of VM 9002 (qemu)",
            FREEZE,
            THAW,
            "ERROR: Backup of VM 9002 failed - the backup was stopped from AltaStor",
            "TASK ERROR: job errors",
        ]
        cluster.stop_during_task = True
        with self.stop_while_vzdump_runs(cluster):
            with self.assertRaisesRegex(TaskStopRequested, "^Session stopped; what it wrote was discarded$"):
                self.run_session(cluster)
        self.assertEqual(cluster.shell_.stops, [("backup-9002", "task-1")])
        self.assertEqual(cluster.killed, [])
        self.assertFalse(hasattr(cluster.shell_, "cleaned"))
        self.assertIn("Asked the provider to stop the backup at its next step", self.messages())

    def test_a_task_killed_all_the_same_is_repaired_and_the_stop_says_what_stays(self):
        cluster = FakeCluster(None, {"status": "stopped", "exitstatus": "unexpected status"})
        cluster.log = ["INFO: Starting Backup of VM 9002 (qemu)", FREEZE]
        cluster.stop_during_task = True
        cluster.shell_.stop_error = NodeHelperError("The node helper on pve1 refused stop-run: unknown command")
        cluster.shell_.leftovers = {
            "vmid": 9002,
            "lock": "backup",
            "done": ["freed the fleecing images local-lvm:vm-9002-fleece-0", "removed the lock backup of VM 9002"],
            "left": ["the guest's file systems stay frozen: no agent; thaw them with qm guest cmd 9002 fsfreeze-thaw"],
        }
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            with self.stop_while_vzdump_runs(cluster):
                with self.assertRaises(TaskStopRequested) as raised:
                    self.run_session(cluster)
        self.assertEqual(
            str(raised.exception),
            "Session stopped; what it wrote was discarded. On node node1, what the vzdump task left on VM 9002 stays: "
            "the guest's file systems stay frozen: no agent; thaw them with qm guest cmd 9002 fsfreeze-thaw",
        )
        self.assertEqual(cluster.shell_.cleaned, [("backup-9002", True)])
        removed = cluster.shell_.removed
        last_removal = len(removed) - 1 - removed[::-1].index("/run/abr/backup-9002.json")
        self.assertLess(removed.index("clean-backup backup-9002"), last_removal)
        self.assertIn(
            "The vzdump task ended without its clean-up; on node node1 AltaStor freed the fleecing images "
            "local-lvm:vm-9002-fleece-0; removed the lock backup of VM 9002",
            self.messages(),
        )

    def test_a_task_someone_else_killed_fails_the_session_with_what_stays(self):
        cluster = FakeCluster(None, {"status": "stopped", "exitstatus": "unexpected status"})
        cluster.log = ["INFO: Starting Backup of VM 9002 (qemu)"]
        cluster.shell_.leftovers = {
            "vmid": 9002,
            "lock": "backup",
            "done": [],
            "left": ["VM 9002 keeps the lock backup ...; remove it with qm unlock 9002"],
        }
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "ERROR"):
            with self.assertRaisesRegex(
                PveBackupError,
                r"failed: the task was killed before vzdump's clean-up ran \(PVE reports \"unexpected status\"\)\. "
                r"On node node1, what the vzdump task left on VM 9002 stays: VM 9002 keeps the lock backup \.\.\.; "
                r"remove it with qm unlock 9002$",
            ):
                self.run_session(cluster)
        self.assertEqual(cluster.shell_.cleaned, [("backup-9002", False)])

    def test_a_helper_that_cannot_repair_leaves_the_commands_in_the_message(self):
        cluster = FakeCluster(None, {"status": "stopped", "exitstatus": "unexpected status"})
        cluster.log = ["INFO: Starting Backup of VM 9002 (qemu)"]
        cluster.shell_.leftovers = NodeHelperError("The node helper on pve1 could not carry out clean-backup: boom")
        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            with self.assertRaisesRegex(
                PveBackupError,
                r"could not repair VM 9002: .*boom\. On the node, thaw the guest with qm guest cmd 9002 fsfreeze-thaw, "
                r".*qm unlock 9002$",
            ):
                self.run_session(cluster)

    def test_a_task_killed_before_it_started_on_the_vm_leaves_the_vms_lock_alone(self):
        cluster = FakeCluster(None, {"status": "stopped", "exitstatus": "unexpected status"})
        cluster.log = ["INFO: starting new backup job: vzdump 9002", "INFO: trying to get global lock - waiting..."]
        cluster.stop_during_task = True
        with self.stop_while_vzdump_runs(cluster):
            with self.assertRaisesRegex(TaskStopRequested, "^Session stopped; what it wrote was discarded$"):
                self.run_session(cluster)
        self.assertEqual(cluster.killed, [UPID])
        self.assertFalse(hasattr(cluster.shell_, "cleaned"))

    def messages(self) -> str:
        return "\n".join(str(item.get("message") or "") for item in self.progress)

    def test_a_run_that_ended_well_is_kept_when_the_stop_came_too_late(self):
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        with self.stop_while_vzdump_runs(cluster):
            outcome = self.run_session(cluster)
        self.assertTrue(outcome["stop_requested_after_completion"])
        self.assertEqual(self.discarded, [])

    def test_a_session_the_server_lost_follows_its_task_again(self):
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        earlier = {"pve_run": {"upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", "log_lines": 120}}
        cluster.shell_.files[RESULT_FILE] = json.dumps(cluster.result).encode()
        outcome = self.run_session(cluster, result=earlier)
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.api.followed, [{"upid": UPID, "log_start": 120}])
        self.assertNotIn("/run/abr/backup-9002.json", cluster.shell_.written)
        self.assertEqual(outcome["pve_run"]["log_lines"], 121)

    def test_a_task_followed_again_is_registered_from_the_result_file_of_its_own_storage(self):
        """Also when the record of the run does not name the storage, as an earlier version wrote it."""
        result_file = "/run/abr/backup-9002-abr-inv1.result.json"
        for recorded in ({"storage": "abr-inv1"}, {}):
            with self.subTest(recorded=recorded):
                cluster = FakeCluster(self.full_result())
                cluster.access.storage = "abr-inv1"
                cluster.shell_.files[result_file] = json.dumps(cluster.result).encode()
                earlier = {"pve_run": {"upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", **recorded}}
                outcome = self.run_session(cluster, result=earlier)
                self.assertEqual(cluster.api.started, [])
                self.assertEqual(outcome["pve_run"]["storage"], "abr-inv1")
                self.assertIn(result_file, cluster.shell_.removed)

    def test_a_vzdump_run_the_server_lost_while_starting_it_is_found_by_its_run_and_registered(self):
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        cluster.shell_.files[RESULT_FILE] = json.dumps(cluster.result).encode()
        cluster.tasks = [{"upid": UPID, "user": "abr@pve!altastor-inv1", "starttime": 1795000002}]
        cluster.task_logs[UPID] = ["INFO: run task-1: backup of VM 9002 to s3://backups/pve"]
        earlier = {
            "pve_run": {
                "state": "starting",
                "node": "node1",
                "vmid": "9002",
                "run_id": "task-1",
                "prepared_at": 1795000000.0,
            }
        }
        removed = []
        with patch.object(pve_backup, "_remove_left_session_data", lambda *args: removed.append(args)):
            outcome = self.run_session(cluster, result=earlier)
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.api.followed, [{"upid": UPID, "log_start": 0}])
        self.assertEqual(removed, [])
        self.assertEqual(outcome["pve_run"]["upid"], UPID)

    def test_a_vzdump_run_that_never_started_starts_again_from_a_clean_folder(self):
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        cluster.task_logs[UPID] = ["INFO: run another-session: backup of VM 9002"]
        cluster.tasks = [{"upid": UPID, "user": "abr@pve!altastor-inv1", "starttime": 1795000002}]
        earlier = {
            "pve_run": {
                "state": "starting",
                "node": "node1",
                "vmid": "9002",
                "run_id": "task-1",
                "prepared_at": 1795000000.0,
            }
        }
        removed = []
        with patch.object(pve_backup, "_remove_left_session_data", lambda *args: removed.append(args)):
            self.run_session(cluster, result=earlier)
        self.assertEqual(len(cluster.api.started), 1)
        self.assertEqual(len(removed), 1)

    def test_the_session_records_that_it_starts_vzdump_before_it_starts_it(self):
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        self.run_session(cluster)
        runs = [item["pve_run"] for item in self.progress if "pve_run" in item]
        self.assertEqual((runs[0]["state"], runs[0]["run_id"]), ("starting", "task-1"))
        self.assertEqual(runs[1]["upid"], UPID)

    def test_a_thick_fleecing_storage_without_room_refuses_the_backup_before_vzdump(self):
        cluster = FakeCluster(_result({"scsi0": ("new", "new", "full")}))
        cluster.storages = [{"storage": "local-lvm", "type": "lvm", "active": 1, "avail": 1 << 30}]
        with self.assertRaisesRegex(PveBackupError, "Fleecing storage local-lvm has 1.0 GiB free"):
            self.run_session(cluster)
        self.assertEqual(cluster.api.started, [])

    def _with_object_lock(self, lock_days: int) -> dict:
        locked = {**S3, "metadata": {"s3": {**S3["metadata"]["s3"], "immutability": {"mode": "governance", "retention_days": 7}}}}
        plan = {"lock_days": lock_days, "expires_at": "2027-01-19T00:00:00+00:00"}
        self.enterContext(patch.object(pve_backup, "_resolve_repository", lambda task: locked))
        self.enterContext(patch.dict(pve_backup.REPOSITORIES, {"repo-s3": locked}))
        self.enterContext(patch.object(pve_backup, "_resolve_immutability_plan", lambda task, repository: dict(plan)))
        return plan

    def _messages(self) -> list[str]:
        return [str(update.get("message")) for update in self.progress if update.get("message")]

    def test_a_backup_into_an_object_lock_repository_says_until_when_it_is_held(self):
        plan = self._with_object_lock(8)
        with self.assertLogs(pve_backup.logger, "INFO") as logs:
            outcome = self.run_session(self._full_cluster())

        line = "Object Lock (governance) holds this backup for 8 day(s), until 2027-01-19T00:00:00+00:00; it cannot be deleted before then"
        messages = self._messages()
        self.assertIn(line, messages)
        summary = next(index for index, message in enumerate(messages) if "Proxmox VE backup of web completed" in message)
        self.assertLess(messages.index(line), summary)
        self.assertIn("Proxmox VE backup session task-1: Object Lock holds its data for 8 day(s), until 2027-01-19T00:00:00+00:00", "\n".join(logs.output))
        self.assertEqual(outcome["immutability_generation"], plan)

    def test_a_repository_without_a_lock_adds_no_lock_line(self):
        plan = self._with_object_lock(0)
        outcome = self.run_session(self._full_cluster())

        self.assertFalse(any("Object Lock" in message for message in self._messages()))
        self.assertEqual(outcome["immutability_generation"], plan)

    def test_a_vm_on_a_cluster_is_named_with_its_cluster_in_the_session_and_the_manifest(self):
        outcome = self.run_session(self._full_cluster())

        self.assertIn("VM web (9002) is running on node node1 of cluster pve-lab, which has abr-pve-backup 0.1.0", self._messages())
        self.assertEqual((outcome["cluster_name"], self._saved_manifest()["cluster_name"]), ("pve-lab", "pve-lab"))

    def test_a_standalone_node_names_no_cluster(self):
        cluster = self._full_cluster()
        cluster.cluster_name = None
        outcome = self.run_session(cluster)

        self.assertIn("VM web (9002) is running on node node1, which has abr-pve-backup 0.1.0", self._messages())
        self.assertIsNone(outcome["cluster_name"])
        self.assertIsNone(self._saved_manifest()["cluster_name"])

    def test_a_repository_the_catalog_does_not_hold_has_no_lock_plan(self):
        outcome = self.run_session(self._full_cluster())

        self.assertIsNone(outcome["immutability_generation"])
        self.assertFalse(any("Object Lock" in message for message in self._messages()))

    def _saved_manifest(self) -> dict:
        # The manifest goes to the tool on its standard input: no manifest file is written into the session folder
        self.assertFalse((self.task_root / "manifest.json").exists())
        repository, abr_path, name, text = self.saved_manifests[-1][:4]
        self.assertEqual((abr_path, name), ("pve/web/task-1", "manifest"))
        return json.loads(text)

    def _point_of_vm(self, uuid: str) -> None:
        manifest = self.folder / "old-manifest.json"
        manifest.write_text(json.dumps({"vm_config": {"guest_config": f"name: web\nsmbios1: uuid={uuid}\n"}}))
        point = {
            "id": "point-old",
            "job_id": "job-1",
            "vm_id": "9002",
            "status": "available",
            "created_at": "2026-12-01T10:00:00+00:00",
            "artifact": {"manifest_path": str(manifest)},
        }
        self.enterContext(patch.dict(BACKUPS, {"point-old": point}, clear=True))

    def test_a_vm_created_under_a_deleted_vms_vmid_is_refused_before_vzdump(self):
        self._point_of_vm(OLD_UUID)
        cluster = FakeCluster(_result({"scsi0": ("new", "new", "full")}))
        with (
            patch.dict(CONFIG, {"smbios1": f"uuid={NEW_UUID.upper()}"}),
            self.assertRaisesRegex(
                PveBackupError,
                rf"VM web \(9002\) on node node1 is not the VM this job backed up: its SMBIOS UUID is {NEW_UUID}, "
                rf"and restore point point-old of VMID 9002 was taken from a VM with {OLD_UUID}",
            ),
        ):
            self.run_session(cluster, parameters=PARENT)
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.shell_.written, {})
        self.assertFalse(any(CONTINUES in str(update.get("message")) for update in self.progress))

    def test_the_same_vm_is_backed_up_as_before(self):
        self._point_of_vm(OLD_UUID)
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        with patch.dict(CONFIG, {"smbios1": f"base64=0,uuid={OLD_UUID}"}):
            outcome = self.run_session(cluster, parameters=PARENT)
        self.assertEqual(len(cluster.api.started), 1)
        self.assertEqual(outcome["hypervisor_kind"], "proxmox-ve")
        lines = [str(update.get("message")) for update in self.progress if CONTINUES in str(update.get("message"))]
        self.assertEqual(lines, [f"{CONTINUES} from restore point point-old (session run-0)"])

    def test_a_run_without_a_parent_says_nothing_about_continuing(self):
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        self.run_session(cluster)
        self.assertFalse(any(CONTINUES in str(update.get("message")) for update in self.progress))

    def test_a_disk_level_backup_is_refused(self):
        task = {"id": "t", "hypervisor_id": "inv-1", "resource_type": "disk", "resource_external_id": "9002:scsi0"}
        with self.assertRaisesRegex(PveBackupError, "Proxmox VE backs up whole VMs"):
            run_pve_backup(task)

    def test_a_failure_adds_the_error_line_that_tells_more(self):
        status = {"status": "stopped", "exitstatus": "job errors"}
        message = pve_backup._failure(
            "9002", "n1", status, None, ["cannot setup backup access without fleecing", "job errors"]
        )
        self.assertEqual(
            message,
            "vzdump of VM 9002 on node n1 failed: job errors; "
            "the task log says: cannot setup backup access without fleecing",
        )

    def test_a_failure_does_not_repeat_the_cause_of_the_one_disk_it_names(self):
        status = {"status": "stopped", "exitstatus": "job errors"}
        killed = "abr-nbd-tool was ended by SIGKILL"
        lines = [f"drive-scsi0: {killed}", f"Backup of VM 9002 failed - backup of drive-scsi0 failed: {killed}"]
        one = pve_backup._failure("9002", "n1", status, {"error": f"backup of drive-scsi0 failed: {killed}"}, lines)
        self.assertEqual(one, f"vzdump of VM 9002 on node n1 failed: backup of drive-scsi0 failed: {killed}")

        both = f"backup of drive-scsi0 drive-scsi1 failed: {killed}"
        two = pve_backup._failure("9002", "n1", status, {"error": both}, lines)
        self.assertEqual(
            two,
            f"vzdump of VM 9002 on node n1 failed: {both}; the task log says: drive-scsi0: {killed}",
            "with two disks named, the line says which of them the cause is of",
        )


class LostShareTests(unittest.TestCase):
    SHARE = "//192.0.2.5/abr-repo$"
    CLOSED = (
        "vzdump of VM 9002 on node n1 failed: backup of drive-scsi0 drive-scsi1 failed: writing "
        "'/run/abr/mnt/job-1/9002/task-1/scsi0.abrd' failed when it was closed: {error}; Failed to close the data file "
        "of backup 'scsi0'!"
    )

    def test_a_write_that_fails_on_the_mounted_share_names_the_node_the_share_and_the_disk(self):
        for error in ("Resource temporarily unavailable", "Host is down", "Connection reset by peer", "Input/output error"):
            with self.subTest(error=error):
                message = self.CLOSED.format(error=error)

                self.assertEqual(
                    pve_backup.lost_share_message("n1", self.SHARE, message),
                    f"n1 lost the repository share {self.SHARE} while writing scsi0: {message}",
                )

    def test_every_disk_written_when_the_share_went_is_named(self):
        message = (
            "writing 65536 bytes to '/run/abr/mnt/job-1/9002/task-1/scsi1.abrd' failed: Host is down; "
            "writing '/run/abr/mnt/job-1/9002/task-1/scsi0.abrd' failed when it was closed: Host is down"
        )

        self.assertIn("while writing scsi0, scsi1: ", pve_backup.lost_share_message("n1", self.SHARE, message))

    def test_a_read_that_fails_on_the_mounted_share_says_reading(self):
        message = "reading 4096 bytes at 0 from '/run/abr/mnt/job-1/9002/task-0/scsi0.abrd' failed: Host is down"

        self.assertEqual(
            pve_backup.lost_share_message("n1", self.SHARE, message),
            f"n1 lost the repository share {self.SHARE} while reading scsi0: {message}",
        )

    def test_a_full_share_a_mount_failure_and_an_s3_repository_keep_their_own_message(self):
        full = self.CLOSED.format(error="No space left on device")
        mount = "mounting //192.0.2.5/abr-repo$ failed: mount error(115): could not connect to 192.0.2.5"
        for share, message in ((self.SHARE, full), (self.SHARE, mount), ("", self.CLOSED.format(error="Host is down"))):
            with self.subTest(message=message[:40], share=share):
                self.assertIsNone(pve_backup.lost_share_message("n1", share, message))


class LostS3Tests(unittest.TestCase):
    TIMED_OUT = (
        "vzdump of VM 9002 on node n1 failed: backup of drive-scsi1 failed: Error aborting multipart upload: curlCode: "
        "28, Timeout was reached; Details: Connection timed out after 5002 milliseconds"
    )
    ADVICE = (
        "; Failed to remove the partial backup 'scsi1', it has to be deleted manually!; the partial backup "
        "'pve/web/task-1/scsi1' could not be removed, delete it with the 'remove' command"
    )
    COMMAND = "aws s3 rm --recursive --endpoint-url http://s3.example.com:9000 s3://backups/pve/web/task-1/"

    def test_the_provider_advice_to_remove_a_partial_backup_by_hand_is_dropped(self):
        tail = "; the task log says: ERROR: Backup of VM 9002 failed - job errors"
        self.assertEqual(pve_backup.without_removal_advice(self.TIMED_OUT + self.ADVICE + tail), self.TIMED_OUT + tail)
        self.assertEqual(pve_backup.without_removal_advice(self.TIMED_OUT + self.ADVICE), self.TIMED_OUT)
        self.assertEqual(pve_backup.without_removal_advice(self.TIMED_OUT), self.TIMED_OUT)

    def test_a_failure_that_is_only_the_advice_falls_back_to_the_task_error_and_drops_empty_log_lines(self):
        advice = self.ADVICE.lstrip("; ")
        status = {"status": "stopped", "exitstatus": "job errors"}
        failure = pve_backup._failure("9002", "n1", status, {"error": advice}, [f"drive-scsi1: {advice}"])
        self.assertEqual(failure, "vzdump of VM 9002 on node n1 failed: job errors")

    def test_a_lost_endpoint_names_the_node_the_storage_the_bucket_and_the_disk(self):
        self.assertEqual(
            pve_backup.lost_s3_message("n1", S3, self.TIMED_OUT),
            f"n1 lost the connection to the S3 storage http://s3.example.com:9000 (bucket backups) while writing "
            f"scsi1: {self.TIMED_OUT}",
        )

    def test_every_disk_written_when_the_endpoint_went_is_named(self):
        message = "backup of drive-scsi0 drive-scsi1 failed: curlCode: 7, Connection refused"
        self.assertIn("while writing scsi0, scsi1: ", pve_backup.lost_s3_message("n1", S3, message))

    def test_a_repository_without_an_endpoint_is_named_by_its_bucket_once(self):
        repository = {"type": "s3", "metadata": {"s3": {"bucket": "backups"}}}
        self.assertEqual(
            pve_backup.lost_s3_message("n1", repository, "curlCode: 7, Connection refused"),
            "n1 lost the connection to the S3 storage of bucket backups: curlCode: 7, Connection refused",
        )

    def test_errors_that_are_not_the_s3_storage_keep_their_own_message(self):
        named = "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: curlCode: 28, timed out"
        share = {"id": "repo-smb", "type": "cifs", "path": "/mnt/share"}
        for repository, message in (
            (S3, named),
            (S3, "Access Denied"),
            (S3, "backup of drive-scsi0 failed: unable to connect to VM 9002 qmp socket - Connection refused"),
            (S3, "vzdump failed; the task log says: guest-fsfreeze-freeze timed out, curlCode: 28"),
            (share, self.TIMED_OUT),
        ):
            with self.subTest(message=message[:50]):
                self.assertIsNone(pve_backup.lost_s3_message("n1", repository, message))

    def test_backups_left_in_the_bucket_are_named_with_a_command_for_its_endpoint(self):
        self.assertEqual(
            pve_backup.left_in_storage(S3, "pve/web/task-1", ["scsi0", "scsi1"]),
            f"AltaStor could not remove scsi0, scsi1 that this run wrote in pve/web/task-1: delete them with an S3 "
            f"client, for example {self.COMMAND}",
        )
        aws = {"type": "s3", "metadata": {"s3": {"bucket": "backups"}}}
        self.assertTrue(
            pve_backup.left_in_storage(aws, "p/t", ["scsi0"]).endswith(
                "delete it with an S3 client, for example aws s3 rm --recursive s3://backups/p/t/"
            )
        )

    def test_backups_object_lock_holds_are_named_as_kept_until_their_retention_expires(self):
        locked = {"mode": "compliance", "retention_days": 7}
        repository = {**S3, "metadata": {"s3": {**S3["metadata"]["s3"], "immutability": locked}}}
        self.assertEqual(
            pve_backup.left_in_storage(repository, "pve/web/task-1", ["scsi0"]),
            "Object Lock keeps scsi0 that this run wrote in pve/web/task-1: it belongs to no restore point and can "
            "only be removed once its retention expires",
        )

    def test_what_the_server_could_not_check_is_named_with_the_command(self):
        def unreachable(*args, **kw):
            raise pve_backup.StorageToolError("curlCode: 28, Timeout was reached")

        with (
            patch.object(pve_backup, "list_disk_tool_backups", unreachable),
            self.assertLogs(pve_backup.logger, "WARNING"),
        ):
            note = pve_backup._left_in_bucket(S3, "pve/web/task-1", ["scsi0"], [])
        self.assertEqual(
            note,
            "AltaStor could not reach the S3 storage to remove what this run wrote in pve/web/task-1: once it answers, "
            f"delete what stays there with an S3 client, for example {self.COMMAND}",
        )

    def test_a_backup_the_listing_still_shows_is_named_and_nothing_is_said_when_it_is_gone(self):
        with patch.object(pve_backup, "list_disk_tool_backups", lambda *a, **kw: {"scsi0", "other"}):
            note = pve_backup._left_in_bucket(S3, "pve/web/task-1", ["scsi0"], [])
        self.assertIn("could not remove scsi0 that", note)
        with patch.object(pve_backup, "list_disk_tool_backups", lambda *a, **kw: set()):
            self.assertEqual(pve_backup._left_in_bucket(S3, "pve/web/task-1", ["scsi0"], []), "")
        self.assertEqual(pve_backup._left_in_bucket({"id": "r", "path": "/b"}, "/b/t", ["scsi0"], ["scsi0"]), "")


BASE_UPID = "UPID:node1:00275893:0512A6E8:6B002DCA:vzdump:9002:abr@pve!altastor-inv1:"


def _stopped_previous(**changes) -> dict:
    """The manifest of a vzdump run of the stopped VM, as the chain's previous point."""
    pve = {
        "task_id": "task-0",
        "upid": BASE_UPID,
        "node": "node1",
        "power_state": "stopped",
        "config_digest": "abc123",
        "firewall_digest": "fw-1",
    }
    pve.update(changes)
    return {
        "task_id": "task-0",
        "pve": pve,
        "vm_config": {"guest_config": "name: web\n", "firewall_config": None},
        "disks": [
            {
                "drive": "scsi0",
                "abr_path": "pve/web/task-0",
                "abr_backup_name": "scsi0",
                "store_mode": "full",
                "change_id": "snapshot-access:abr",
                "capacity_bytes": 5 << 30,
            },
            {
                "drive": "efidisk0",
                "abr_path": "pve/web/task-0",
                "abr_backup_name": "efidisk0",
                "store_mode": "full",
                "change_id": "snapshot-access:abr",
                "capacity_bytes": 528 << 10,
            },
        ],
    }


class SessionFolderTests(SessionTests):
    def setUp(self):
        super().setUp()
        self.layouts: list[dict] = []
        self.enterContext(
            patch.object(
                pve_backup,
                "_resolve_backup_storage_layout",
                lambda **kw: self.layouts.append(kw) or (self.folder, self.task_root, "pve/web/task-1"),
            )
        )
        self.addCleanup(BACKUPS.pop, "point-by-name", None)

    def _cluster(self) -> FakeCluster:
        cluster = FakeCluster(_result({"scsi0": ("new", "new", "full"), "efidisk0": ("new", "new", "full"), "tpmstate0": ("new", "new", "full")}))
        cluster.shell_.files[RESULT_FILE] = json.dumps(cluster.result).encode()
        return cluster

    def test_a_new_session_records_its_folder_before_it_starts_vzdump(self):
        self.run_session(self._cluster())

        self.assertIsNone(self.layouts[0]["chain"])
        recorded = next(index for index, item in enumerate(self.progress) if item.get("backup_root") == str(self.task_root))
        starting = next(index for index, item in enumerate(self.progress) if isinstance(item.get("pve_run"), dict))
        self.assertLess(recorded, starting)
        self.assertFalse(self.progress[recorded]["log_entry"])

    def test_a_resumed_session_keeps_the_folder_it_recorded(self):
        earlier = {
            "pve_run": {"upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", "log_lines": 120},
            "backup_root": "/elsewhere/job-1/9002/task-1",
        }

        self.run_session(self._cluster(), parameters={"parent_point_id": "point-by-name"}, result=earlier)

        self.assertEqual(self.layouts[0]["chain"], Path("job-1") / "9002")

    def test_a_session_an_older_server_started_is_resumed_in_the_folder_it_chose_by_name(self):
        earlier = {"pve_run": {"upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", "log_lines": 120}}
        for name, points, folder in (
            ("no earlier backup", {}, Path("web")),
            (
                "the newest by-name folder of the VM",
                {"point-by-name": {"id": "point-by-name", "job_id": "job-0", "vm_id": "9002", "repository_id": "repo-s3",
                                   "created_at": "2026-11-01T00:00:00Z", "artifact": {"backup_root": "/c/web-before-rename/task-0"}}},
                Path("web-before-rename"),
            ),
        ):
            with self.subTest(name):
                BACKUPS.update(points)
                self.layouts.clear()

                self.run_session(self._cluster(), result=json.loads(json.dumps(earlier)))

                self.assertEqual(self.layouts[0]["chain"], folder)


class FinishedBeforeRestartTests(SessionTests):
    """A session that follows its vzdump task again asks first whether the repository holds its finished backup."""

    EARLIER = {"pve_run": {"upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", "log_lines": 120}}
    REPORTED = {"operation": "backup", "progress": 100, "point_id": "point-1", "restore_point_id": "point-1"}

    def setUp(self):
        super().setUp()
        self.asked: list[dict] = []
        self.answer: dict | None = None
        self.addCleanup(catalog_events.remove_handlers)
        catalog_events.on_session_left_open(lambda task: self.asked.append(task) or self.answer)

    def _cluster(self) -> FakeCluster:
        cluster = FakeCluster(_result({"scsi0": ("new", "new", "full"), "efidisk0": ("new", "new", "full"), "tpmstate0": ("new", "new", "full")}))
        cluster.shell_.files[RESULT_FILE] = json.dumps(cluster.result).encode()
        return cluster

    def test_a_finished_backup_is_reported_and_its_task_is_not_followed_again(self):
        self.answer = {"result": dict(self.REPORTED), "point": {"id": "point-1"}}
        cluster = FakeCluster(None)

        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            outcome = self.run_session(cluster, result=json.loads(json.dumps(self.EARLIER)))

        self.assertEqual(self.asked[0]["result"]["backup_root"], str(self.task_root))
        self.assertEqual((cluster.api.started, cluster.api.followed), ([], []))
        self.assertEqual(self.discarded, [])
        self.assertEqual(outcome["restore_point_id"], "point-1")
        self.assertEqual(outcome["pve_run"], self.EARLIER["pve_run"])
        self.assertEqual(
            self.progress[-1]["message"],
            "The server stopped while this backup ran, and the repository holds its finished backup: restore point "
            "point-1 was registered from the manifest of the session, and nothing was removed",
        )

    def test_a_run_the_server_lost_while_starting_it_is_asked_about_too(self):
        self.answer = {"result": dict(self.REPORTED), "point": {"id": "point-1"}}
        earlier = {"pve_run": {"state": "starting", "node": "node1", "vmid": "9002", "run_id": "task-1"}}

        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            outcome = self.run_session(FakeCluster(None), result=earlier)

        self.assertEqual(outcome["point_id"], "point-1")

    def test_a_backup_that_is_not_finished_follows_its_task_as_before(self):
        cluster = self._cluster()

        outcome = self.run_session(cluster, result=json.loads(json.dumps(self.EARLIER)))

        self.assertEqual(len(self.asked), 1)
        self.assertEqual(cluster.api.followed, [{"upid": UPID, "log_start": 120}])
        self.assertEqual(outcome["pve_run"]["log_lines"], 121)

    def test_a_new_session_is_not_asked_about(self):
        self.run_session(self._cluster())

        self.assertEqual(self.asked, [])

    def test_a_run_that_fails_removes_nothing_when_the_repository_could_not_tell(self):
        self.answer = {"unknown": "its manifest cannot be read: Connection timed out"}

        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            with self.assertRaises(PveBackupError) as raised:
                self.run_session(FakeCluster(None), result=json.loads(json.dumps(self.EARLIER)))

        self.assertEqual(self.discarded, [])
        self.assertEqual(
            str(raised.exception),
            "vzdump of VM 9002 on node node1 failed: the provider left no result file for this run. After the server "
            "restarted, whether the backup of this session is finished in pve/web/task-1 in bucket backups could not "
            "be checked (its manifest cannot be read: Connection timed out), so what it had written was left there. A "
            "rebuild of the repository registers it when it is finished",
        )

    def test_a_stop_removes_nothing_when_the_repository_could_not_tell(self):
        self.answer = {"unknown": "Connection timed out"}
        cluster = FakeCluster(
            _result({"scsi0": ("new", "new", "full")}, status="error"),
            {"status": "stopped", "exitstatus": "interrupted by signal"},
        )
        cluster.stop_during_task = True

        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"):
            with patch.object(pve_backup, "cancel_requested", lambda _session_id: True):
                with self.assertRaisesRegex(TaskStopRequested, "could not be checked \\(Connection timed out\\)"):
                    self.run_session(cluster, result=json.loads(json.dumps(self.EARLIER)))

        self.assertTrue(cluster.stopped_by_task)
        self.assertEqual(self.discarded, [])


class UnchangedReasonTests(unittest.TestCase):
    VZDUMP = {"upid": BASE_UPID, "type": "vzdump", "id": "9002"}

    def reason(
        self,
        previous: dict,
        *,
        node: str = "node1",
        config: str = "abc123",
        firewall: str = "fw-1",
        tasks: list | None = None,
    ):
        return pve_backup.unchanged_reason(
            previous, {}, node, "9002", config, firewall, [self.VZDUMP] if tasks is None else tasks
        )

    def test_a_vm_that_has_not_run_since_has_no_reason_to_be_read_again(self):
        other_vm = {"upid": "UPID:x", "type": "qmstart", "id": "9003"}
        later_backup = {"upid": "UPID:y", "type": "vzdump", "id": "9002"}
        self.assertIsNone(self.reason(_stopped_previous(), tasks=[self.VZDUMP, other_vm, later_backup]))

    def test_each_sign_of_a_change_is_named(self):
        cases = [
            (self.reason(_stopped_previous(upid="")), "its previous backup records no vzdump run to compare with"),
            (
                self.reason(_stopped_previous(power_state="running")),
                "it was running when its previous backup was taken",
            ),
            (
                self.reason(_stopped_previous(), node="node2"),
                "it moved from node node1 to node node2 since its previous backup",
            ),
            (
                self.reason(_stopped_previous(firewall_digest=None)),
                "its previous backup recorded no digest of its configuration and firewall settings",
            ),
            (self.reason(_stopped_previous(), config="changed"), "its configuration changed since its previous backup"),
            (
                self.reason(_stopped_previous(), firewall="changed"),
                "its firewall settings changed since its previous backup",
            ),
            (
                self.reason(_stopped_previous(), tasks=[]),
                "the task history of node node1 no longer reaches back to its previous backup",
            ),
            (
                self.reason(
                    _stopped_previous(),
                    tasks=[self.VZDUMP, {"type": "qmstop", "id": "9002"}, {"type": "qmstart", "id": "9002"}],
                ),
                "the node's task history shows qmstart, qmstop since its previous backup",
            ),
        ]
        for found, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(found, expected)


LOCK_FAILED = {"state": "failed", "error": "Cannot take ownership of scsi0.abrd: NT_STATUS_ACCESS_DENIED", "failed_at": "now"}


class LockWarningTests(SessionTests):
    def warnings(self):
        return [update["warning"] for update in self.progress if isinstance(update.get("warning"), dict)]

    def cluster(self, state="running"):
        cluster = FakeCluster(
            _result({"scsi0": ("new", "new", "full"), "efidisk0": ("new", "new", "full"), "tpmstate0": ("new", "new", "full")})
        )
        cluster.log = [FREEZE, THAW, *cluster.log]
        cluster.state = state
        return cluster

    def test_a_lock_that_fails_warns_once_with_its_code_and_the_vm_name(self):
        with patch.object(pve_backup.session_lock, "lock_task_session", return_value=dict(LOCK_FAILED)):
            outcome = self.run_session(self.cluster())

        self.assertEqual(self.warnings(), [{"code": "session_lock_failed", "message": outcome["warnings"][0], "vm_name": "web"}])
        self.assertEqual(len(outcome["warnings"]), 1)
        self.assertIn("could not be locked against the hosts: Cannot take ownership", outcome["warnings"][0])
        self.assertEqual(outcome["session_lock"]["state"], "failed")

    def test_the_session_is_closed_to_the_share_account_before_the_manifest_is_written(self):
        order: list[str] = []

        def seen(step):
            return lambda *args, **kwargs: order.append(f"{step} after {len(self.saved_manifests)} manifest")

        with patch.object(pve_backup.session_lock, "close_task_session", side_effect=seen("close")), patch.object(
            pve_backup.session_lock, "lock_task_session", side_effect=seen("lock")
        ):
            self.run_session(self.cluster())

        self.assertEqual(order, ["close after 0 manifest", "lock after 1 manifest"])

    def test_a_lock_that_works_adds_no_warning(self):
        locked = {"state": "locked", "items": 5, "seconds": 0.1, "locked_at": "now"}
        with patch.object(pve_backup.session_lock, "lock_task_session", return_value=locked):
            outcome = self.run_session(self.cluster())

        self.assertEqual((self.warnings(), outcome["warnings"]), ([], []))
        self.assertTrue(any("Locked the session against the hosts" in str(update.get("message")) for update in self.progress))


class StoppedVmTests(SessionTests):
    def setUp(self):
        super().setUp()
        self.empties: list[list[str]] = []
        self.enterContext(
            patch.object(
                pve_backup,
                "run_disk_tool_json",
                lambda args, timeout: self.empties.append(args) or {"stored_data_size": 96},
            )
        )

    def stopped_cluster(self) -> FakeCluster:
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("new", "new", "full"),
                    "efidisk0": ("new", "new", "full"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        cluster.state = "stopped"
        cluster.tasks = [{"upid": BASE_UPID, "type": "vzdump", "id": "9002"}]
        return cluster

    def test_a_stopped_vm_that_has_not_run_gets_a_point_without_changes_and_no_vzdump_run(self):
        self.previous = _stopped_previous()
        cluster = self.stopped_cluster()
        outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.task_queries, [{"vmid": "9002", "since": 0x6B002DCA, "source": "all", "limit": 1000}])
        empty = self.empties[0]

        def option(name: str) -> str:
            return empty[empty.index(name) + 1]

        self.assertEqual(empty[0], "empty")
        self.assertEqual((option("--folder"), option("--path")), ("backups", "pve/web"))
        self.assertEqual((option("--name"), option("--parent")), ("task-1/scsi0", "task-0/scsi0"))
        self.assertNotIn("--key", empty)
        self.assertEqual(
            (outcome["resolved_backup_type"], outcome["backup_mode"], outcome["unchanged"]),
            ("Incremental", "incremental", True),
        )
        self.assertEqual(
            [(disk["abr_path"], disk["store_mode"], disk["empty"], disk["stored_bytes"]) for disk in outcome["disks"]],
            [("pve/web/task-1", "incremental", True, 96)] * 2,
        )
        manifest = self._saved_manifest()
        self.assertEqual(
            (manifest["pve"]["task_id"], manifest["pve"]["upid"], manifest["pve"]["unchanged_since"]),
            ("task-0", BASE_UPID, "task-0"),
        )
        self.assertEqual(manifest["vm_config"]["guest_config"], "name: web\n")

    def test_a_point_without_changes_in_an_object_lock_repository_says_until_when_it_is_held(self):
        self.previous = _stopped_previous()
        plan = self._with_object_lock(8)
        with self.assertLogs(pve_backup.logger, "INFO") as logs:
            outcome = self.run_session(self.stopped_cluster(), {"resolved_backup_type": "Incremental"})

        self.assertTrue(outcome["unchanged"])
        self.assertIn(
            "Object Lock (governance) holds this backup for 8 day(s), until 2027-01-19T00:00:00+00:00; it cannot be deleted before then",
            self._messages(),
        )
        self.assertIn("Proxmox VE backup session task-1: Object Lock holds its data for 8 day(s)", "\n".join(logs.output))
        self.assertEqual(outcome["immutability_generation"], plan)

    def test_a_point_without_changes_names_the_cluster_of_the_node(self):
        self.previous = _stopped_previous()
        outcome = self.run_session(self.stopped_cluster(), {"resolved_backup_type": "Incremental"})

        self.assertTrue(outcome["unchanged"])
        self.assertTrue(any("node node1 of cluster pve-lab has run only backups of it since" in message for message in self._messages()))
        self.assertEqual(self._saved_manifest()["cluster_name"], "pve-lab")

    def test_a_point_without_changes_whose_lock_fails_warns_once_with_its_code(self):
        self.previous = _stopped_previous()
        with patch.object(pve_backup.session_lock, "lock_task_session", return_value=dict(LOCK_FAILED)):
            outcome = self.run_session(self.stopped_cluster(), {"resolved_backup_type": "Incremental"})

        coded = [update["warning"] for update in self.progress if isinstance(update.get("warning"), dict)]
        self.assertEqual([(w["code"], w["vm_name"]) for w in coded], [("session_lock_failed", "web")])
        self.assertEqual(len(outcome["warnings"]), 1)
        self.assertTrue(outcome["unchanged"])

    def test_an_encrypted_chain_gets_its_key_for_the_empty_incrementals(self):
        self.previous = _stopped_previous()
        with patch.object(pve_backup, "_resolve_encryption_settings", return_value=(1, "the-key")):
            self.run_session(self.stopped_cluster(), {"resolved_backup_type": "Incremental"})
        self.assertEqual(self.empties[0][-2:], ["--key", "the-key"])

    def test_a_job_set_to_full_runs_vzdump_for_a_stopped_vm(self):
        self.previous = _stopped_previous()
        cluster = self.stopped_cluster()
        self.run_session(cluster, {"resolved_backup_type": "Incremental", "pve_unchanged_stopped_vm": "full"})
        self.assertEqual(len(cluster.api.started), 1)
        self.assertEqual(self.empties, [])

    def test_a_stopped_vm_that_ran_is_read_with_new_bitmaps_and_no_warning(self):
        self.previous = _stopped_previous()
        cluster = self.stopped_cluster()
        cluster.tasks.append({"upid": "UPID:z", "type": "qmstart", "id": "9002"})
        outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        run = cluster.shell_.written["/run/abr/backup-9002.json"]
        self.assertEqual({disk["bitmap"] for disk in run["disks"].values()}, {"new"})
        self.assertEqual(
            (outcome["resolved_backup_type"], outcome["resolved_backup_reason"], outcome["warnings"]),
            ("ActiveFull", "IncrementalFallbackToFull", []),
        )
        self.assertTrue(any("task history shows qmstart" in str(update.get("message")) for update in self.progress))

    def test_a_running_vm_after_a_point_without_changes_chains_onto_its_vzdump_run(self):
        self.previous = {**_stopped_previous(), "task_id": "task-skipped"}
        cluster = FakeCluster(
            _result(
                {
                    "scsi0": ("use", "reuse", "incremental"),
                    "efidisk0": ("use", "reuse", "incremental"),
                    "tpmstate0": ("new", "new", "full"),
                }
            )
        )
        cluster.log = [FREEZE, THAW, *cluster.log]
        with patch.object(pve_backup, "last_vzdump_task", lambda *args: "task-0"):
            outcome = self.run_session(cluster, {"resolved_backup_type": "Incremental"})
        self.assertEqual(outcome["warnings"], [])
        self.assertEqual(outcome["resolved_backup_type"], "Incremental")


class JobOptionTests(unittest.TestCase):
    def test_the_option_takes_skip_or_full(self):
        from python.srv.services import api_errors
        from python.srv.services.engine import job_records

        self.assertEqual(
            job_records._validate_task_parameters({"pve_unchanged_stopped_vm": "FULL"})["pve_unchanged_stopped_vm"], "full"
        )
        with self.assertRaises(api_errors.ApiError) as raised:
            job_records._validate_task_parameters({"pve_unchanged_stopped_vm": "never"})
        self.assertIn("task_parameters.pve_unchanged_stopped_vm must be one of: skip, full", raised.exception.message)


class FleecingRoomTests(unittest.TestCase):
    GIB = 1 << 30

    def room(self, avail, needed, thick):
        return pve_backup.fleecing_room({"storage": "local-lvm", "avail": avail}, needed, thick, self.GIB)

    def test_a_storage_with_room_for_every_disk_is_fine(self):
        self.assertEqual(self.room(10 * self.GIB, 10 * self.GIB, True), (None, None))

    def test_a_thick_storage_must_hold_every_disk(self):
        refusal, _warning = self.room(5 * self.GIB, 10 * self.GIB, True)
        self.assertIn("PVE reserves the full size of the VM's disks there, 10.0 GiB", refusal)

    def test_a_thin_storage_warns_below_the_disks_and_refuses_below_the_floor(self):
        refusal, warning = self.room(5 * self.GIB, 10 * self.GIB, False)
        self.assertIsNone(refusal)
        self.assertIn("if the guest overwrites more than that before the backup has read it", warning)
        refusal, _warning = self.room(self.GIB // 2, 10 * self.GIB, False)
        self.assertIn("has only 512.0 MiB free", refusal)

    def test_a_storage_that_does_not_tell_its_room_is_not_checked(self):
        self.assertEqual(pve_backup.fleecing_room({"storage": "x"}, 10 * self.GIB, True, self.GIB), (None, None))

    def test_thick_lvm_and_zfs_without_sparse_reserve_the_full_size(self):
        cluster = FakeCluster(None)
        self.assertTrue(pve_backup.fleecing_thick(cluster, {"storage": "big", "type": "lvm"}))
        self.assertFalse(pve_backup.fleecing_thick(cluster, {"storage": "thin", "type": "lvmthin"}))
        self.assertTrue(pve_backup.fleecing_thick(cluster, {"storage": "tank", "type": "zfspool"}))
        cluster.storage_configs = [
            {"storage": "other", "type": "zfspool"},
            {"storage": "tank", "type": "zfspool", "sparse": 1},
        ]
        self.assertFalse(pve_backup.fleecing_thick(cluster, {"storage": "tank", "type": "zfspool"}))
        self.assertTrue(pve_backup.fleecing_thick(cluster, {"storage": "other", "type": "zfspool"}))


class StartedTaskTests(unittest.TestCase):
    """A task started by abr-core's token for the VM, found after the server lost its UPID."""

    class Api:
        def __init__(self, tasks, logs):
            self.tasks_, self.logs = tasks, logs

        def tasks(self, node, **filters):
            return list(self.tasks_)

        def task_log(self, upid, start=0, limit=None):
            return self.logs.get(upid, [])

    def find(self, tasks, logs, **options):
        return pve_backup.find_started_task(
            self.Api(tasks, logs),
            "node1",
            vmid="9002",
            task_type="vzdump",
            user="abr@pve!t",
            run_id="run-1",
            since=1795000000,
            **options,
        )

    def test_the_task_that_names_the_run_is_found_among_other_users_and_runs(self):
        tasks = [
            {"upid": "U1", "user": "root@pam", "starttime": 1795000001},
            {"upid": "U2", "user": "abr@pve!t", "starttime": 1795000002},
            {"upid": "U3", "user": "abr@pve!t", "starttime": 1795000003},
        ]
        logs = {"U1": ["INFO: run run-1: backup"], "U2": ["INFO: run run-0: backup"], "U3": ["INFO: run run-1: backup"]}
        self.assertEqual(self.find(tasks, logs), "U3")

    def test_a_vmid_the_session_chose_takes_its_newest_task_when_none_names_the_run(self):
        tasks = [{"upid": "U2", "user": "abr@pve!t", "starttime": 1795000002}]
        self.assertIsNone(self.find(tasks, {}))
        self.assertEqual(self.find(tasks, {}, any_of_vm=True), "U2")


class ProgressTimeoutTests(unittest.TestCase):
    def timeout(self, gib: int, **options) -> int:
        with patch.dict("os.environ", ENV):
            run = build_run_file(
                run_id="t",
                task_user="abr@pve!a",
                storage="abr",
                vmid="9002",
                repository={},
                secrets={},
                disks=[{"drive": "scsi0", "capacity_bytes": gib << 30}],
                bitmaps={"scsi0": "new"},
                compression=3,
                immutability=None,
                now=datetime(2026, 11, 20, tzinfo=timezone.utc),
                **options,
            )
        return run["disks"]["drive-scsi0"]["progress_timeout"]

    def test_a_disk_may_report_no_progress_for_15_minutes(self):
        self.assertEqual(self.timeout(80), 900)

    def test_a_large_disk_gets_the_time_one_percent_takes_at_1_mb_per_second(self):
        self.assertEqual(self.timeout(1000), 10240)

    def test_the_time_a_job_asks_for_is_the_least(self):
        self.assertEqual(self.timeout(80, tool_timeout_seconds=1800), 1800)
        self.assertEqual(self.timeout(1000, tool_timeout_seconds=1800), 10240)

    def test_only_a_bandwidth_limit_of_1_mib_per_second_needs_more(self):
        self.assertEqual(self.timeout(1000, bandwidth_limit=1), 20480)
        self.assertEqual(self.timeout(1000, bandwidth_limit=2), 10240)
        self.assertEqual(self.timeout(1000, bandwidth_limit=90), 10240)


class BandwidthTests(unittest.TestCase):
    def test_the_run_file_carries_the_whole_limit_and_one_disk_at_a_time_only_with_a_limit(self):
        common = dict(
            run_id="t",
            task_user="abr@pve!a",
            storage="abr",
            vmid="9002",
            repository={},
            secrets={},
            disks=_disks(),
            bitmaps={disk["drive"]: "new" for disk in _disks()},
            compression=3,
            immutability=None,
            now=datetime(2026, 11, 20, tzinfo=timezone.utc),
        )
        with patch.dict("os.environ", ENV):
            limited = build_run_file(**common, bandwidth_limit=90)
            free = build_run_file(**common)
            tiny = build_run_file(**common, bandwidth_limit=1)
        self.assertEqual((limited["options"]["bwlimit"], limited["options"]["parallel_disks"]), (90, 1))
        self.assertEqual((tiny["options"]["bwlimit"], tiny["options"]["parallel_disks"]), (1, 1))
        self.assertNotIn("bwlimit", free["options"])
        self.assertNotIn("fleecing_storage", free["options"])
        self.assertEqual(free["options"]["parallel_disks"], int(ENV.get("ALTASTOR_PVE_PARALLEL_DISKS", 4)))

    def test_the_job_option_takes_whole_mib_per_second_and_0_removes_it(self):
        from python.srv.services import api_errors
        from python.srv.services.engine import job_records

        self.assertEqual(job_records._validate_task_parameters({"pve_bandwidth_limit": 200})["pve_bandwidth_limit"], 200)
        self.assertIsNone(job_records._validate_task_parameters({"pve_bandwidth_limit": 0})["pve_bandwidth_limit"])
        for wrong in (-1, "fast", 1.5):
            with self.subTest(wrong=wrong), self.assertRaises(api_errors.ApiError) as raised:
                job_records._validate_task_parameters({"pve_bandwidth_limit": wrong})
            self.assertIn("pve_bandwidth_limit must be a whole number of MiB/s", raised.exception.message)


class BandwidthOptionCliTests(unittest.TestCase):
    def test_job_edit_takes_the_limit_and_refuses_a_negative_one(self):
        import contextlib
        import io

        from python.cli.parsing.parser_builder import build_parser
        from python.cli.services.job_service import JobService

        args = build_parser().parse_args(["job", "edit", "--name", "PVE-9002", "--bandwidth-limit", "120"])
        self.assertEqual(JobService._build_task_parameter_updates(args)["pve_bandwidth_limit"], 120)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as error:
            build_parser().parse_args(["job", "edit", "--name", "PVE-9002", "--bandwidth-limit", "-5"])
        self.assertIn("the bandwidth limit cannot be negative", error.getvalue())


class InterruptedSessionTests(unittest.TestCase):
    def test_a_session_following_a_vzdump_task_runs_again_and_others_fail(self):
        records = {
            "pve": {
                "id": "pve",
                "status": "running",
                "task_type": "backup",
                "result": {"pve_run": {"upid": UPID, "node": "node1"}},
            },
            "pve-before-start": {"id": "pve-before-start", "status": "running", "task_type": "backup", "result": {}},
            "done": {"id": "done", "status": "completed", "task_type": "backup", "result": {"pve_run": {"upid": UPID}}},
        }
        persisted: dict[str, dict] = {}

        def persist(record):
            persisted[record["id"]] = record
            records[record["id"]] = record

        with patch.object(backup_catalog, "catalog_records", lambda collection: list(records.values())), patch.object(
            backup_catalog, "persist_task", persist
        ), patch.object(backup_catalog, "_start_interrupted_task_sweep", lambda tasks: None):
            with self.assertLogs("python.srv.services.backup_catalog", "WARNING"):
                failed = backup_catalog.fail_interrupted_tasks()
        self.assertEqual(failed, 1)
        self.assertEqual(persisted["pve"]["status"], "queued")
        self.assertIn("follows that task again", persisted["pve"]["logs"][-1]["message"])
        self.assertEqual(persisted["pve-before-start"]["status"], "failed")
        self.assertNotIn("done", persisted)


class ConsistencyTests(unittest.TestCase):
    def outcome(self, lines, *, running=True, agent="1"):
        state: dict = {}
        for line in lines:
            pve_backup.quiesce_line(state, line)
        return pve_backup.backup_consistency(state, running=running, agent=agent, vm_name="web", vmid="9002")

    def test_a_freeze_and_thaw_make_a_file_system_consistent_backup(self):
        self.assertEqual(self.outcome([FREEZE, "INFO: drive-scsi0: 50%", THAW]), ("filesystem", None, None))

    def test_a_failed_freeze_is_crash_consistent_and_named(self):
        state: dict = {}
        failure = "ERROR: VM 9002 qmp command 'guest-fsfreeze-freeze' failed - got timeout"
        flagged = [pve_backup.quiesce_line(state, line) for line in (FREEZE, failure, THAW, "ERROR: thaw failed")]
        consistency, reason, warning = pve_backup.backup_consistency(state, running=True, agent="1", vm_name="web", vmid="9002")

        self.assertEqual(flagged, [False, True, False, False])
        self.assertEqual((consistency, reason), ("crash", "freeze_failed"))
        self.assertIn("could not freeze its file systems (VM 9002 qmp command 'guest-fsfreeze-freeze' failed - got timeout)", warning)

    def test_each_skipped_freeze_names_its_reason(self):
        disabled = "INFO: skipping guest filesystem freeze - disabled in VM options"
        cases = (
            ([disabled], "0", "agent_disabled", "qm set 9002 --agent 1"),
            ([disabled], "", "agent_disabled", "not enabled"),
            ([disabled], "enabled=0", "agent_disabled", "not enabled"),
            ([disabled], "1,freeze-fs-on-backup=0", "freeze_disabled", "guest agent option freeze-fs"),
            ([disabled], "enabled=1,guest-fsfreeze=0", "freeze_disabled", "guest agent option freeze-fs"),
            ([disabled], "1,freeze-fs=off", "freeze_disabled", "guest agent option freeze-fs"),
            ([disabled], "enabled=yes,freeze-fs=off", "freeze_disabled", "guest agent option freeze-fs"),
            ([disabled], "off", "agent_disabled", "not enabled"),
            ([], "on", "not_frozen", "did not freeze"),
            ([], "enabled=True,type=virtio", "not_frozen", "did not freeze"),
            (["INFO: skipping guest filesystem freeze - some future reason"], "1", "not_frozen", "did not freeze"),
            (["INFO: skipping guest filesystem freeze - agent configured but not running?"], "1", "agent_not_running", "qemu-guest-agent"),
            (["INFO: skipping guest-agent 'fs-freeze', agent configured but not running?"], "1", "agent_not_running", "does not answer"),
            ([], "1", "not_frozen", "did not freeze"),
        )
        for lines, agent, reason, text in cases:
            with self.subTest(lines=lines, agent=agent):
                consistency, got, warning = self.outcome(lines, agent=agent)
                self.assertEqual((consistency, got), ("crash", reason))
                self.assertIn(text, warning)
                self.assertIn("crash consistent", warning)

    def test_a_freeze_error_over_several_lines_is_kept_whole(self):
        state: dict = {}
        flagged = [pve_backup.quiesce_line(state, line) for line in (FREEZE, "ERROR: first part", "ERROR: second part", THAW, "ERROR: later")]

        self.assertEqual(flagged, [False, True, True, False, False])
        self.assertEqual(state["error"], "first part second part")

    def test_what_vzdump_did_decides_before_the_power_state_read_earlier(self):
        self.assertEqual(self.outcome([FREEZE, THAW], running=False), ("filesystem", None, None))
        self.assertEqual(
            pve_backup.backup_consistency(None, running=False, agent="0", vm_name="web", vmid="9002"), (None, None, None)
        )

    def test_an_already_frozen_guest_is_file_system_consistent(self):
        self.assertEqual(
            self.outcome(["INFO: skipping guest filesystem freeze - already frozen"]), ("filesystem", None, None)
        )

    def test_a_vm_that_was_not_running_is_crash_consistent_without_a_warning(self):
        self.assertEqual(self.outcome([], running=False, agent="0"), ("crash", "vm_not_running", None))

    def test_a_run_whose_freeze_lines_were_not_read_records_nothing(self):
        self.assertEqual(
            pve_backup.backup_consistency(None, running=True, agent="1", vm_name="web", vmid="9002"), (None, None, None)
        )


class ConsistencySessionTests(SessionTests):
    def cluster(self, *lines, state="running"):
        cluster = FakeCluster(
            _result({"scsi0": ("new", "new", "full"), "efidisk0": ("new", "new", "full"), "tpmstate0": ("new", "new", "full")})
        )
        cluster.log = [*lines, *cluster.log]
        cluster.state = state
        return cluster

    def warnings(self):
        return [update["warning"] for update in self.progress if isinstance(update.get("warning"), dict)]

    def test_a_frozen_guest_records_a_file_system_consistent_backup(self):
        outcome = self.run_session(self.cluster(FREEZE, THAW))

        self.assertEqual((outcome["consistency"], outcome["consistency_reason"], outcome["warnings"]), ("filesystem", None, []))
        self.assertEqual(outcome["pve_run"]["quiesce"], {"freeze": "issued", "thaw": True})
        self.assertTrue(any("file-system consistent" in str(update.get("message")) for update in self.progress))

    def test_a_running_vm_without_the_agent_is_crash_consistent_with_a_coded_warning(self):
        outcome = self.run_session(self.cluster("INFO: skipping guest filesystem freeze - disabled in VM options"))

        self.assertEqual((outcome["consistency"], outcome["consistency_reason"]), ("crash", "agent_disabled"))
        self.assertEqual([warning["code"] for warning in self.warnings()], ["crash_consistent"])
        self.assertEqual(self.warnings()[0]["vm_name"], "web")
        self.assertEqual(len(outcome["warnings"]), 1)

    def test_a_failed_freeze_warns_once_and_not_again_as_a_vzdump_error(self):
        failure = "ERROR: VM 9002 qmp command 'guest-fsfreeze-freeze' failed - got timeout"
        outcome = self.run_session(self.cluster(FREEZE, failure, THAW))

        self.assertEqual((outcome["consistency"], outcome["consistency_reason"]), ("crash", "freeze_failed"))
        self.assertEqual(len(outcome["warnings"]), 1)
        self.assertNotIn("vzdump reported errors", outcome["warnings"][0])

    def test_a_vm_that_was_stopped_is_crash_consistent_without_a_warning(self):
        outcome = self.run_session(self.cluster(state="stopped"))

        self.assertEqual((outcome["consistency"], outcome["consistency_reason"], outcome["warnings"]), ("crash", "vm_not_running", []))

    def test_the_manifest_carries_the_consistency_and_the_warning(self):
        manifests: list[dict] = []
        with patch.object(pve_backup, "_write_manifest", lambda task, manifest, *args: manifests.append(manifest) or {}):
            self.run_session(self.cluster("INFO: skipping guest filesystem freeze - disabled in VM options"))

        self.assertEqual((manifests[0]["consistency"], manifests[0]["consistency_reason"]), ("crash", "agent_disabled"))
        self.assertTrue(any("not enabled" in warning for warning in manifests[0]["warnings"]))

    def test_the_run_records_the_power_state_as_soon_as_it_starts(self):
        self.run_session(self.cluster(FREEZE, THAW, state="stopped"))

        recorded = [update["pve_run"] for update in self.progress if isinstance(update.get("pve_run"), dict)]
        self.assertTrue(recorded)
        self.assertTrue(all(run.get("power_state") == "stopped" for run in recorded), recorded)

    def test_a_resumed_run_keeps_the_freeze_it_recorded_before_the_restart(self):
        cluster = self.cluster()
        cluster.shell_.files[RESULT_FILE] = json.dumps(cluster.result).encode()
        earlier = {
            "pve_run": {
                "upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", "log_lines": 120,
                "power_state": "running", "quiesce": {"freeze": "issued", "thaw": True},
            }
        }
        outcome = self.run_session(cluster, result=earlier)

        self.assertEqual((outcome["consistency"], outcome["consistency_reason"], outcome["warnings"]), ("filesystem", None, []))

    def test_a_resumed_run_from_before_this_was_recorded_leaves_it_unknown_without_a_warning(self):
        cluster = self.cluster()
        cluster.shell_.files[RESULT_FILE] = json.dumps(cluster.result).encode()
        earlier = {"pve_run": {"upid": UPID, "node": "node1", "vmid": "9002", "run_id": "task-1", "log_lines": 120}}
        outcome = self.run_session(cluster, result=earlier)

        self.assertEqual((outcome["consistency"], outcome["consistency_reason"], outcome["warnings"]), (None, None, []))
        self.assertNotIn("quiesce", outcome["pve_run"])



class PendingManifestTests(unittest.TestCase):
    def write(self, refused):
        from python.srv.core.storage_tool import StorageToolError
        from python.srv.services import session_manifests

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        task_root = root / "job" / "9002" / "task-1"
        task_root.mkdir(parents=True)
        order: list[str] = []
        updates: list[tuple] = []
        task = {"id": "task-1", "job_id": "job-1", "parameters": {}}
        manifest = {"vm_name": "web", "vm_external_id": "9002", "disks": []}
        repository = {"id": "repo-1", "name": "repo", "type": "local", "path": str(root)}
        error = StorageToolError("Failed to put the metadata in place: Is a directory") if refused else None
        with (
            patch.object(session_manifests, "save_metadata", side_effect=error),
            patch.object(session_manifests, "apply_repository_immutability"),
            patch.object(pve_backup, "make_durable", side_effect=lambda *a, **k: order.append("flushed")),
        ):
            state = pve_backup._write_manifest(
                task, manifest, repository, str(task_root), task_root, root, [], None,
                lambda *args, **kwargs: (order.append("emitted"), updates.append((args, kwargs))),
            )
        self.addCleanup(session_manifests.drop_manifest, state["point_id"])
        return state, updates, order

    def test_a_manifest_the_repository_does_not_take_warns_the_session_after_the_flush(self):
        state, updates, order = self.write(refused=True)

        self.assertTrue(state["manifest_pending"])
        [(args, kwargs)] = updates
        self.assertEqual(kwargs["warning"]["code"], "manifest_pending")
        self.assertEqual(kwargs["warning"]["vm_name"], "web")
        self.assertIn("Is a directory", kwargs["warning"]["message"])
        self.assertEqual(order, ["flushed", "emitted"])

    def test_a_manifest_the_repository_takes_gives_no_warning(self):
        state, updates, _order = self.write(refused=False)

        self.assertNotIn("manifest_pending", state)
        self.assertEqual(updates, [])


class SizelessCluster(FakeCluster):
    def __init__(self, listed: dict[str, int], asked: dict[str, int]) -> None:
        super().__init__(
            _result({"scsi0": ("new", "new", "full"), "efidisk0": ("new", "new", "full"), "tpmstate0": ("new", "new", "full")})
        )
        self.listed, self.asked, self.volume_paths = listed, asked, []
        plain_get = self.api.get

        def get(path, **params):
            if "/content/" in path:
                self.volume_paths.append(path)
                volume = path.rsplit("/", 1)[-1].replace("%3A", ":")
                if volume not in self.asked:
                    raise PveApiError("no such volume", status=500, path=path)
                return {"size": self.asked[volume]}
            return plain_get(path, **params)

        self.api.get = get

    line = "local-lvm:vm-9002-disk-1"

    def vm_config(self, node, vmid):
        return {**CONFIG, "scsi0": self.line}

    def volume_sizes(self, node, vmid, volumes):
        return {volume: self.listed[volume] for volume in volumes if volume in self.listed}


class SizelessDiskTests(SessionTests):
    def run_file(self, cluster: SizelessCluster) -> dict:
        self.run_session(cluster)
        return cluster.shell_.written["/run/abr/backup-9002.json"]

    def test_a_disk_without_a_size_in_its_line_takes_the_size_its_storage_lists(self):
        cluster = SizelessCluster({"local-lvm:vm-9002-disk-1": 5 << 30}, {})

        run = self.run_file(cluster)

        self.assertEqual(run["disks"]["drive-scsi0"]["size"], 5 << 30)
        self.assertEqual(cluster.volume_paths, [])

    def test_a_volume_the_storage_does_not_list_for_the_vm_is_asked_for_its_size(self):
        cluster = SizelessCluster({}, {"local-lvm:vm-9002-disk-1": 5 << 30})

        run = self.run_file(cluster)

        self.assertEqual(run["disks"]["drive-scsi0"]["size"], 5 << 30)
        self.assertEqual(cluster.volume_paths, ["/nodes/node1/storage/local-lvm/content/local-lvm%3Avm-9002-disk-1"])

    def test_a_disk_whose_size_nobody_tells_fails_before_vzdump_and_says_what_to_do(self):
        cluster = SizelessCluster({}, {})

        with self.assertRaises(PveBackupError) as raised:
            self.run_session(cluster)

        self.assertEqual(
            str(raised.exception),
            "The size of disk scsi0 (local-lvm:vm-9002-disk-1) of VM web (9002) is unknown: its line in the VM configuration "
            "has no size= and its storage local-lvm does not tell it (no such volume). Run qm disk rescan --vmid 9002 on "
            "node node1, then run the job again",
        )
        self.assertEqual(cluster.api.started, [])

    def test_a_device_passed_through_without_a_size_is_told_how_to_get_one(self):
        cluster = SizelessCluster({}, {})
        cluster.line = "/dev/disk/by-id/ata-disk1"

        with self.assertRaises(PveBackupError) as raised:
            self.run_session(cluster)

        self.assertIn("it is a device passed through, whose size no storage tells", str(raised.exception))
        self.assertIn("qm set 9002 --scsi0 /dev/disk/by-id/ata-disk1,size=<size> on node node1", str(raised.exception))
        self.assertEqual(cluster.volume_paths, [])

if __name__ == "__main__":
    unittest.main()
