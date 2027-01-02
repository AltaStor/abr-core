# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import functools
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
)
from python.srv.core.s3_diagnosis import S3Reply
from python.srv.core.storage_tool import MetadataNotFound
from python.srv.core.task_executor import TaskStopRequested
from python.srv.plugins.pve import pve_restore
from python.srv.plugins.pve.node_helper import NodeHelperError, NodeHelperUnsupported
from python.srv.plugins.pve.pve import (
    PveAccess,
    PveError,
    guest_config_identity_uid,
    identity_uid,
    restore_metadata,
    vm_name_problem,
)
from python.srv.plugins.pve.pve_api import PveApiError, PveTaskLost
from python.srv.plugins.pve.pve_restore import (
    PveRestoreError,
    RestoreLog,
    adapter_targets,
    archive_name,
    build_run_file,
    chain_bytes,
    disk_chain,
    disk_targets,
    map_lines,
    point_ctime,
    qualified_chains,
    restore_guest_config,
    restore_repository,
    run_pve_restore,
)
from python.srv.plugins.pve.ssh import CommandResult
from python.srv.services import backup_catalog, session_lock, session_manifests
from python.srv.services.engine import inventory_admin, restore_targets, vm_platforms
from python.tests.srv.pve.fake_helper import FakeHelper

ENV = {"ALTASTOR_PVE_RUN_FILE_MINUTES": "60", "ALTASTOR_S3_READ_THREADS": "8", "ALTASTOR_S3_READ_AHEAD": "16"}
NODE = "node1"
UPID = "UPID:node1:0004B3A2:01C9F3E1:691F0A2B:qmrestore:120:abr@pve!altastor-inv1:"
START_UPID = "UPID:node1:0004B3A3:01C9F3E2:691F0A2C:qmstart:120:abr@pve!altastor-inv1:"

S3 = {
    "id": "repo-s3",
    "name": "S3",
    "type": "s3",
    "metadata": {
        "s3": {
            "bucket": "backups",
            "endpoint_url": "http://s3.example.com:9000",
            "access_key": "abr-dev",
            "secret_key": "s3-secret",
            "path_style": True,
        }
    },
}

GUEST_CONFIG = """bios: ovmf
boot: order=scsi0
efidisk0: local-lvm:vm-9002-disk-0,efitype=4m,size=528K
memory: 2048
name: web
net0: virtio=BC:24:11:00:00:01,bridge=vmbr0,firewall=1
net1: e1000=BC:24:11:00:00:02,bridge=vmbr1
scsi0: local-lvm:vm-9002-disk-1,size=5G
tpmstate0: local-lvm:vm-9002-disk-2,size=4M,version=v2.0
#qmdump#map:efidisk0:drive-efidisk0:local-lvm:raw:
#qmdump#map:scsi0:drive-scsi0:local-lvm:raw:
#qmdump#map:tpmstate0:drive-tpmstate0-backup:local-lvm:raw:
"""

CONFIG = {
    "bios": "ovmf",
    "cores": 2,
    "sockets": 1,
    "memory": "2048",
    "ostype": "l26",
    "name": "web",
    "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0,firewall=1",
    "net1": "e1000=BC:24:11:00:00:02,bridge=vmbr1",
    "scsi0": "local-lvm:vm-9002-disk-1,size=5G",
    "efidisk0": "local-lvm:vm-9002-disk-0,efitype=4m,size=528K",
    "tpmstate0": "local-lvm:vm-9002-disk-2,size=4M,version=v2.0",
}

SIZES = {"scsi0": 5 << 30, "efidisk0": 540672, "tpmstate0": 4 << 20}


def _disk(drive: str, task: str, mode: str, storage: str = "local-lvm") -> dict:
    return {
        "index": list(SIZES).index(drive) + 1,
        "drive": drive,
        "disk_label": drive,
        "datastore_path": f"{storage}:vm-9002-disk-{list(SIZES).index(drive)}",
        "storage": storage,
        "capacity_bytes": SIZES[drive],
        "store_mode": mode,
        "abr_path": f"pve/web/{task}",
        "abr_backup_name": drive,
    }


def _manifest(task: str, modes: dict[str, str]) -> dict:
    return {
        "hypervisor_kind": "proxmox-ve",
        "vm_name": "web",
        "vm_external_id": "9002",
        "disks": [_disk(drive, task, mode) for drive, mode in modes.items()],
        "vm_config": {
            **restore_metadata("9002", "web", NODE, CONFIG),
            "guest_config": GUEST_CONFIG,
            "firewall_config": "[OPTIONS]\nenable: 1\n",
        },
    }


# The TPM state is backed up in full every time; the other disks chain onto the first full.
CHAIN = [
    ("point-a", "task-a", {"scsi0": "full", "efidisk0": "full", "tpmstate0": "full"}),
    ("point-b", "task-b", {"scsi0": "incremental", "efidisk0": "incremental", "tpmstate0": "full"}),
    ("point-c", "task-c", {"scsi0": "incremental", "efidisk0": "incremental", "tpmstate0": "full"}),
]


class ChainTests(unittest.TestCase):
    def points(self, chain=CHAIN):
        return [{"id": point_id} for point_id, _task, _modes in chain], [
            _manifest(task, modes) for _point_id, task, modes in chain
        ]

    def test_each_disk_starts_at_its_newest_full_backup(self):
        points, manifests = self.points()
        names = {drive: [layer["abr_backup_name"] for layer in disk_chain(points, manifests, drive)] for drive in SIZES}
        paths = {drive: [layer["abr_path"] for layer in disk_chain(points, manifests, drive)] for drive in SIZES}
        self.assertEqual(paths["scsi0"], ["pve/web/task-a", "pve/web/task-b", "pve/web/task-c"])
        self.assertEqual(paths["tpmstate0"], ["pve/web/task-c"])
        self.assertEqual(names["efidisk0"], ["efidisk0", "efidisk0", "efidisk0"])

    def test_a_synthetic_full_starts_a_chain_too(self):
        chain = [*CHAIN[:2], ("point-c", "task-c", {"scsi0": "synthetic-full", "efidisk0": "incremental"})]
        points, manifests = self.points(chain)
        self.assertEqual([layer["abr_path"] for layer in disk_chain(points, manifests, "scsi0")], ["pve/web/task-c"])

    def test_a_disk_missing_from_a_point_starts_again_at_its_next_full(self):
        chain = [
            CHAIN[0],
            ("point-b", "task-b", {"efidisk0": "incremental"}),
            ("point-c", "task-c", {"scsi0": "full", "efidisk0": "incremental"}),
        ]
        points, manifests = self.points(chain)
        self.assertEqual([layer["abr_path"] for layer in disk_chain(points, manifests, "scsi0")], ["pve/web/task-c"])

    def test_sessions_copied_under_another_prefix_are_read_from_the_repository_they_are_in_now(self):
        repository = {"id": "repo-b", "name": "B", "type": "s3", "metadata": {"s3": {"bucket": "lab", "prefix": "copy"}}}
        self.enterContext(patch.dict(REPOSITORIES, {"repo-b": repository}))
        points, manifests = self.points()
        for point, manifest, (_point_id, task, _modes) in zip(points, manifests, CHAIN):
            point.update(
                {
                    "repository_id": "repo-b",
                    "repository_type": "s3",
                    "artifact": {"session": f"web/{task}", "disks": [{"abr_path": f"copy/web/{task}", "abr_backup_name": "scsi0"}]},
                }
            )
            manifest.update({"storage_mode": "s3", "session": f"web/{task}", "repository_storage_path": f"pve/web/{task}"})

        paths = [layer["abr_path"] for layer in disk_chain(points, manifests, "scsi0", repository)]
        self.assertEqual(paths, ["copy/web/task-a", "copy/web/task-b", "copy/web/task-c"])

        elsewhere = {"id": "repo-c", "name": "C", "type": "s3"}
        paths = [layer["abr_path"] for layer in disk_chain(points, manifests, "scsi0", elsewhere)]
        self.assertEqual(paths, ["pve/web/task-a", "pve/web/task-b", "pve/web/task-c"])

    def test_a_chain_without_a_full_backup_is_refused(self):
        points, manifests = self.points([("point-b", "task-b", {"scsi0": "incremental"})])
        with self.assertRaisesRegex(PveRestoreError, "no full backup of disk scsi0"):
            disk_chain(points, manifests, "scsi0")

    def test_chains_across_session_folders_name_each_backup_below_their_common_folder(self):
        points, manifests = self.points()
        common, names = qualified_chains({drive: disk_chain(points, manifests, drive) for drive in SIZES})
        self.assertEqual(common, "pve/web")
        self.assertEqual(names["scsi0"], ["task-a/scsi0", "task-b/scsi0", "task-c/scsi0"])
        self.assertEqual(names["tpmstate0"], ["task-c/tpmstate0"])

    def test_chains_within_one_session_are_plain_names(self):
        points, manifests = self.points(CHAIN[:1])
        common, names = qualified_chains({drive: disk_chain(points, manifests, drive) for drive in SIZES})
        self.assertEqual((common, names["scsi0"]), ("pve/web/task-a", ["scsi0"]))

    def test_a_chain_counts_what_its_backups_hold_and_a_disk_without_sizes_counts_its_capacity(self):
        points, manifests = self.points()
        for position, manifest in enumerate(manifests):
            for disk in manifest["disks"]:
                if disk["drive"] != "efidisk0":
                    disk.update(logical_bytes=(position + 1) << 20, stored_bytes=(position + 1) << 10)
        chains = {drive: disk_chain(points, manifests, drive) for drive in SIZES}
        self.assertEqual(chain_bytes(chains, SIZES, "logical_bytes"), (6 << 20) + (3 << 20) + SIZES["efidisk0"])
        self.assertEqual(chain_bytes(chains, SIZES, "stored_bytes"), (6 << 10) + (3 << 10) + SIZES["efidisk0"])


class GuestConfigTests(unittest.TestCase):
    def test_the_backup_config_is_kept_when_nothing_changes(self):
        self.assertEqual(restore_guest_config(GUEST_CONFIG), GUEST_CONFIG)

    def test_name_storages_and_bridges_change_and_other_lines_stay(self):
        text = restore_guest_config(
            GUEST_CONFIG,
            name="web-restored",
            storages={"scsi0": "local-zfs", "tpmstate0": "backup-dir"},
            bridges={"net1": "vmbr9"},
        )
        lines = text.splitlines()
        self.assertIn("name: web-restored", lines)
        self.assertIn("#qmdump#map:scsi0:drive-scsi0:local-zfs:raw:", lines)
        self.assertIn("#qmdump#map:tpmstate0:drive-tpmstate0-backup:backup-dir:raw:", lines)
        self.assertIn("#qmdump#map:efidisk0:drive-efidisk0:local-lvm:raw:", lines)
        self.assertIn("net0: virtio=BC:24:11:00:00:01,bridge=vmbr0,firewall=1", lines)
        self.assertIn("net1: e1000=BC:24:11:00:00:02,bridge=vmbr9", lines)
        self.assertIn("scsi0: local-lvm:vm-9002-disk-1,size=5G", lines)
        self.assertEqual(len(lines), len(GUEST_CONFIG.splitlines()))

    def test_links_go_down_when_adapters_are_not_to_connect(self):
        lines = restore_guest_config(GUEST_CONFIG, link_down=True).splitlines()
        self.assertIn("net0: virtio=BC:24:11:00:00:01,bridge=vmbr0,firewall=1,link_down=1", lines)
        self.assertIn("net1: e1000=BC:24:11:00:00:02,bridge=vmbr1,link_down=1", lines)

    def test_a_config_without_a_name_gets_one(self):
        text = restore_guest_config("memory: 512\n", name="web-restored")
        self.assertEqual(text, "name: web-restored\nmemory: 512\n")

    def test_a_disk_left_out_loses_its_map_line_and_keeps_its_config_line(self):
        config = GUEST_CONFIG + "scsi10: /dev/disk/by-id/ata-disk-1,size=5G\n#qmdump#map:scsi10:drive-scsi10::raw:\n"
        lines = restore_guest_config(config, left_out={"scsi10"}).splitlines()
        self.assertIn("scsi10: /dev/disk/by-id/ata-disk-1,size=5G", lines)
        self.assertNotIn("#qmdump#map:scsi10:drive-scsi10::raw:", lines)
        self.assertIn("#qmdump#map:scsi0:drive-scsi0:local-lvm:raw:", lines)

    def test_the_map_lines_tell_which_disks_pve_restores(self):
        self.assertEqual(
            map_lines(GUEST_CONFIG)["tpmstate0"],
            {"device": "drive-tpmstate0-backup", "storage": "local-lvm", "format": "raw"},
        )


class PlacementTests(unittest.TestCase):
    disks = [
        _disk("scsi0", "t", "full"),
        _disk("efidisk0", "t", "full", "local-dir"),
        _disk("tpmstate0", "t", "full"),
    ]

    def test_a_new_vms_disks_go_where_mapped_by_position_by_storage_or_to_the_restores_storage(self):
        parameters = {
            "target_datastore_name": "local-lvm",
            "datastore_map": {"local-dir": "backup-dir"},
            "disk_datastore_map": [{"index": 3, "target_datastore": "local-zfs"}],
        }
        self.assertEqual(
            disk_targets(self.disks, parameters, None),
            {"scsi0": "local-lvm", "efidisk0": "backup-dir", "tpmstate0": "local-zfs"},
        )

    def test_in_place_disks_stay_where_the_vm_keeps_them_now(self):
        current = {"scsi0": "local-zfs:vm-9002-disk-1,size=5G", "efidisk0": "local-zfs:vm-9002-disk-0,size=528K"}
        self.assertEqual(
            disk_targets(self.disks, {"target_datastore_name": "ignored"}, current),
            {"scsi0": "local-zfs", "efidisk0": "local-zfs", "tpmstate0": "local-lvm"},
        )

    def test_adapters_land_on_the_bridge_mapped_by_position_by_bridge_or_their_own(self):
        vm_config = _manifest("t", {})["vm_config"]
        self.assertEqual([item["target_network"] for item in adapter_targets(vm_config, {})], ["vmbr0", "vmbr1"])
        mapped = adapter_targets(
            vm_config,
            {"network_map": {"vmbr0": "vmbr5"}, "network_adapter_map": [{"index": 1, "target_network": "vmbr7"}]},
        )
        self.assertEqual(
            [(item["label"], item["target_network"]) for item in mapped], [("net0", "vmbr5"), ("net1", "vmbr7")]
        )

    def test_adapters_of_an_older_manifest_come_from_the_vm_config(self):
        vm_config = {"vmid": "9002", "config": CONFIG}
        self.assertEqual([item["source_network"] for item in adapter_targets(vm_config, {})], ["vmbr0", "vmbr1"])


class VmNameTests(unittest.TestCase):
    def test_pve_takes_dns_names_only(self):
        for name in ("web", "web-restored-2", "web.example.com", "A1"):
            self.assertIsNone(vm_name_problem(name), name)
        for name in ("web_restored", "web restored", "-web", "web-", "web..x", "x" * 64, ""):
            self.assertIn("cannot name a Proxmox VE VM", vm_name_problem(name) or "", name)


BACKUP_UID = "4ymsntvfpi2zle62prnl"
OTHER_UID = "dzm3akxoouxsomeir7fx"


class GuestIdentityTests(unittest.TestCase):
    def test_the_uid_is_read_from_meta_wherever_it_stands(self):
        for meta in (
            f"creation-qemu=11.1.3,ctime=1796588230,rtime=1796588230411,uid={BACKUP_UID}",
            f"uid={BACKUP_UID},rtime=1",
            f"uid={BACKUP_UID}",
        ):
            self.assertEqual(identity_uid(meta), BACKUP_UID, meta)

    def test_a_meta_without_a_valid_uid_has_none(self):
        for meta in (None, "", "creation-qemu=9.0.2,ctime=1733", "uid=SHORT", f"uid={BACKUP_UID}x", "uid=0123456789abcdefghij"):
            self.assertEqual(identity_uid(meta), "", meta)

    def test_the_backup_uid_comes_from_the_top_section_of_the_guest_config(self):
        config = f"memory: 2048\nmeta: ctime=1,uid={BACKUP_UID}\n\n[snap1]\nmeta: uid={OTHER_UID}\n"

        self.assertEqual(guest_config_identity_uid(config), BACKUP_UID)
        self.assertEqual(guest_config_identity_uid(f"[snap1]\nmeta: uid={OTHER_UID}\n"), "")
        self.assertEqual(guest_config_identity_uid(GUEST_CONFIG), "")


class RunFileTests(unittest.TestCase):
    def test_the_run_file_restores_each_disk_from_its_chain(self):
        with patch.dict("os.environ", ENV):
            run = build_run_file(
                run_id="task-9",
                task_user="abr@pve!altastor-inv1",
                storage="abr",
                archive=archive_name("9002", 1795467995),
                target_vmid="120",
                guest_config=GUEST_CONFIG,
                firewall_config="",
                repository={"mode": "s3", "folder": "backups", "path": "pve/web", "s3": {"access_key": "AK"}},
                secrets={"key": "k", "secret_key": ""},
                disks=[_disk("scsi0", "t", "full"), _disk("tpmstate0", "t", "full")],
                chains={"scsi0": ["task-a/scsi0", "task-b/scsi0"], "tpmstate0": ["task-b/tpmstate0"]},
                now=datetime(2026, 11, 20, 9, 30, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (run["kind"], run["archive"], run["target_vmid"]), ("restore", "backup/9002/qemu-1795467995", 120)
        )
        self.assertEqual((run["created"], run["expires"]), ("2026-11-20T09:30:00Z", "2026-11-20T10:30:00Z"))
        self.assertEqual(
            run["disks"],
            {
                "drive-scsi0": {"size": 5 << 30, "chain": ["task-a/scsi0", "task-b/scsi0"]},
                "drive-tpmstate0-backup": {"size": 4 << 20, "chain": ["task-b/tpmstate0"]},
            },
        )
        self.assertIsNone(run["firewall_config"])
        self.assertEqual(run["secrets"], {"key": "k"})
        # nbdkit-abr-plugin reads a chain on S3 with the threads and read-ahead of the settings.
        self.assertEqual(run["repository"]["s3"], {"access_key": "AK", "read_threads": 8, "read_ahead": 16})

    def test_a_restore_from_a_folder_gets_no_read_settings(self):
        repository = {"mode": "file", "folder": "/srv/abr", "path": "pve/web"}
        with patch.dict("os.environ", ENV):
            self.assertEqual(restore_repository(repository), repository)

    def test_a_restore_is_named_after_the_points_time(self):
        self.assertEqual(point_ctime({"created_at": "2026-11-17T21:00:00Z"}), 1794949200)
        self.assertEqual(point_ctime({"created_at": "2026-11-17T21:00:00+00:00"}), 1794949200)


class RestoreLogTests(unittest.TestCase):
    def test_progress_counts_each_disk_by_its_size_and_the_log_says_what_happened(self):
        messages = []
        log = RestoreLog(
            {"drive-scsi0": 300, "drive-efidisk0": 100},
            lambda stage, progress, message, **extra: messages.append((progress, message, extra)),
            start=0,
            span=100,
        )
        for line in (
            "INFO: serving drive-efidisk0 from a chain of 1 backup at /dev/nbd0",
            "importing drive 'drive-efidisk0' from '/dev/nbd0'",
            "transferred 100.0 B of 100.0 B (100.00%)",
            "INFO: serving drive-scsi0 from a chain of 2 backups at /dev/nbd0",
            "importing drive 'drive-scsi0' from '/dev/nbd0'",
            "transferred 30.0 B of 300.0 B (10.00%)",
            "transferred 33.0 B of 300.0 B (11.00%)",
            "transferred 150.0 B of 300.0 B (50.00%)",
            'Logical volume "vm-120-disk-0" created.',
        ):
            log.line(line)
        self.assertEqual(log.progress(), 62)
        self.assertEqual(
            [message for _progress, message, _extra in messages],
            [
                "drive-efidisk0: serving a chain of 1 backup at /dev/nbd0",
                "drive-efidisk0: PVE copies it to its new volume (100 B)",
                "drive-efidisk0: 100%",
                "drive-scsi0: serving a chain of 2 backups at /dev/nbd0",
                "drive-scsi0: PVE copies it to its new volume (300 B)",
                "drive-scsi0: 10%",
                "drive-scsi0: 50%",
            ],
        )
        self.assertEqual(log.lines, 9)

    def test_errors_are_kept_for_the_failure_message(self):
        messages = []
        log = RestoreLog({"drive-scsi0": 1}, lambda *args, **extra: messages.append(extra))
        log.line("TASK ERROR: unable to restore VM 120 - storage 'nope' does not exist")
        self.assertEqual(log.errors, ["unable to restore VM 120 - storage 'nope' does not exist"])
        self.assertEqual(messages, [{"log_level": "error"}])


class StalledCopyTests(unittest.TestCase):
    """A disk of 80 GiB, which may stand still for 15 minutes while it is copied."""

    DISK = "drive-scsi0"

    def setUp(self):
        self.now = 0.0

    def log(self, gib: int = 80, **options) -> RestoreLog:
        return RestoreLog(
            {self.DISK: gib << 30}, lambda *args, **extra: None, **{"stall_seconds": 900, **options}, clock=lambda: self.now
        )

    def copied(self, log: RestoreLog, percent: str, at: float) -> None:
        self.now = at
        log.line(f"transferred 1.0 GiB of 80.0 GiB ({percent}%)")

    def test_a_copy_that_stands_still_is_named_with_how_far_it_got(self):
        log = self.log()
        log.line(f"importing drive '{self.DISK}' from '/dev/nbd0'")
        self.copied(log, "28.00", at=60)
        self.now = 959
        self.assertEqual(log.stalled(), "")
        self.now = 960
        self.assertEqual(log.stalled(), "PVE made no progress copying drive-scsi0 for 900 s with 28% of it done")

    def test_a_slow_copy_may_take_any_time(self):
        log = self.log()
        log.line(f"importing drive '{self.DISK}' from '/dev/nbd0'")
        for percent in range(100):
            self.copied(log, f"{percent}.00", at=percent * 800)
            self.assertEqual(log.stalled(), "")

    def test_the_same_percent_again_is_no_progress(self):
        log = self.log()
        log.line(f"importing drive '{self.DISK}' from '/dev/nbd0'")
        self.copied(log, "28.00", at=0)
        self.copied(log, "28.00", at=900)
        self.assertNotEqual(log.stalled(), "")

    def test_a_large_disk_gets_the_time_one_percent_takes(self):
        log = self.log(gib=1000)
        log.line(f"importing drive '{self.DISK}' from '/dev/nbd0'")
        self.copied(log, "28.00", at=0)
        self.now = 10239
        self.assertEqual(log.stalled(), "")
        self.now = 10240
        self.assertNotEqual(log.stalled(), "")

    def test_what_the_node_still_writes_after_the_last_percent_gets_longer(self):
        log = self.log()
        log.line(f"importing drive '{self.DISK}' from '/dev/nbd0'")
        self.copied(log, "100.00", at=0)
        self.now = 8191
        self.assertEqual(log.stalled(), "")
        self.now = 8192
        self.assertEqual(log.stalled(), "PVE made no progress copying drive-scsi0 for 8192 s with 100% of it done")

    def test_a_copy_taken_up_again_after_a_restart_is_watched_from_then_on(self):
        self.now = 5000
        log = self.log(copying=self.DISK)
        self.now = 13191
        self.assertEqual(log.stalled(), "")
        self.now = 13192
        self.assertEqual(log.stalled(), "PVE made no progress copying drive-scsi0 for 8192 s")

    def test_the_tpm_state_is_named_with_the_storage_it_goes_to(self):
        advice = pve_restore.stalled_advice("node1", "S3", {"tpmstate0": "zfs"}, "drive-tpmstate0-backup")
        self.assertIn("the storage the disk goes to (zfs)", advice)

    def test_nothing_is_watched_before_a_disk_is_copied(self):
        log = self.log()
        self.now = 100_000
        self.assertEqual(log.stalled(), "")


# ---- sessions --------------------------------------------------------------------------------------------------


class FakeShell:
    def __init__(self) -> None:
        self.address = "pve1.example.com"
        self.files: dict[str, bytes] = {}
        self.written: dict[str, dict] = {}
        self.removed: list[str] = []
        self.offered: dict[str, dict] = {}
        self.offers: list = []
        self.helper = FakeHelper(self)
        self.nbd = "16\n0\n"

    def make_directory(self, path, mode):
        pass

    def write_file(self, path, data, mode=0o600):
        self.written[path] = json.loads(data)

    def run(self, command, check=True):
        """The node's NBD devices: how many there are, then how many are in use."""
        return CommandResult(0, self.nbd.encode(), b"")

    def read_file(self, path):
        return self.files.get(path)

    def remove_file(self, path):
        self.removed.append(path)
        self.files.pop(path, None)


class _LeftApi:
    def __init__(self, vms, volumes, broken=False):
        self.vms, self.volumes, self.broken = vms, volumes, broken
        self.asked = []

    def get(self, path, **params):
        if self.broken:
            raise PveApiError(f"GET {path}: 595 no route")
        if path.endswith("/qemu"):
            return [{"vmid": vmid} for vmid in self.vms]
        storage = path.split("/storage/")[1].split("/")[0]
        self.asked.append(params)
        found = []
        for volid in self.volumes.get(storage, []):
            backup = re.search(r":backup/vzdump-qemu-(\d+)-", volid)
            owner = re.search(r":(?:[^/]*/)?(?:vm|base)-(\d+)-", volid)
            if backup is not None:
                if backup.group(1) == str(params["vmid"]):
                    found.append({"volid": volid, "vmid": int(backup.group(1)), "content": "backup", "subtype": "qemu"})
            elif owner is None:
                found.append({"volid": volid, "content": "import"})
            elif owner.group(1) == str(params["vmid"]):
                found.append({"volid": volid, "vmid": int(owner.group(1)), "content": "images"})
        return found


class _LeftCluster:
    def __init__(self, vms=(), volumes=None, broken=False):
        self.api = _LeftApi(list(vms), volumes or {}, broken)

    def image_storages(self, node):
        return {"lvm": {}, "zfs": {}}


class WhatIsLeftTests(unittest.TestCase):
    WHY = "DELETE /nodes/n1/qemu/104: Configuration file 'nodes/n1/qemu-server/104.conf' does not exist"

    def test_a_vm_pve_already_removed_is_not_left_to_remove_by_hand(self):
        text = pve_restore.what_is_left(_LeftCluster(), "n1", "104", self.WHY)

        self.assertEqual(text, "PVE had already removed VM 104 the restore created on node n1; nothing of it is left")
        self.assertNotIn("by hand", text)

    def test_volumes_left_of_a_removed_vm_are_named_to_remove_by_hand(self):
        cluster = _LeftCluster(volumes={"lvm": ["lvm:vm-104-disk-0", "lvm:vm-105-disk-0"], "zfs": ["zfs:vm-104-disk-1"]})

        text = pve_restore.what_is_left(cluster, "n1", "104", self.WHY)

        self.assertIn("is gone, but its volumes lvm:vm-104-disk-0, zfs:vm-104-disk-1 are left; remove them by hand", text)
        self.assertNotIn("vm-105", text)

    def test_an_import_image_on_the_storage_is_not_named_as_a_volume_of_the_vm(self):
        cluster = _LeftCluster(volumes={"lvm": ["lvm:vm-104-disk-0"], "zfs": ["zfs:import/debian13.qcow2", "zfs:iso/debian.iso"]})

        text = pve_restore.what_is_left(cluster, "n1", "104", self.WHY)

        self.assertIn("is gone, but its volumes lvm:vm-104-disk-0 are left", text)
        self.assertNotIn("import/", text)
        self.assertNotIn("iso/", text)

        text = pve_restore.what_is_left(_LeftCluster(volumes={"zfs": ["zfs:import/debian13.qcow2"]}), "n1", "104", self.WHY)

        self.assertEqual(text, "PVE had already removed VM 104 the restore created on node n1; nothing of it is left")

    def test_a_vzdump_archive_of_the_vmid_is_not_named_as_a_volume_of_the_vm(self):
        archive = "zfs:backup/vzdump-qemu-104-2026_12_08-14_04_01.vma.zst"
        cluster = _LeftCluster(volumes={"zfs": [archive]})

        text = pve_restore.what_is_left(cluster, "n1", "104", self.WHY)

        self.assertEqual(text, "PVE had already removed VM 104 the restore created on node n1; nothing of it is left")
        self.assertTrue(all(params.get("content") == "images" for params in cluster.api.asked))

        cluster = _LeftCluster(volumes={"lvm": ["lvm:vm-104-disk-0"], "zfs": [archive, "zfs:vm-104-disk-1"]})

        text = pve_restore.what_is_left(cluster, "n1", "104", self.WHY)

        self.assertIn("is gone, but its volumes lvm:vm-104-disk-0, zfs:vm-104-disk-1 are left; remove them by hand", text)
        self.assertNotIn("vzdump", text)

    def test_a_vm_still_there_is_left_to_remove_by_hand_as_before(self):
        text = pve_restore.what_is_left(_LeftCluster(vms=[104]), "n1", "104", "VM is locked (create)")

        self.assertEqual(text, "VM 104 the restore created on node n1 could not be removed (VM is locked (create)); remove it by hand")

    def test_a_node_that_cannot_be_asked_keeps_the_by_hand_advice(self):
        text = pve_restore.what_is_left(_LeftCluster(broken=True), "n1", "104", self.WHY)

        self.assertIn("could not be removed", text)
        self.assertIn("remove it by hand", text)


class FakeApi:
    def __init__(self, cluster: "FakeCluster") -> None:
        self.cluster = cluster
        self.started: list[tuple[str, dict]] = []
        self.followed: list[dict] = []

    def tasks(self, node, **filters):
        self.cluster.task_queries.append(filters)
        return list(self.cluster.pve_tasks)

    def task_log(self, upid, start=0, limit=None):
        return list(self.cluster.task_logs.get(upid, []))

    def get(self, path, **params):
        if isinstance(self.cluster.replication, Exception):
            raise self.cluster.replication
        return self.cluster.replication if path == "/cluster/replication" else None

    def put(self, path, **params):
        self.cluster.puts.append((path, params))
        for privilege, keys in self.cluster.refused.items():
            if set(params) & keys:
                raise PveApiError(f"PUT {path}: Permission check failed ({privilege})", status=403, path=path)
        self.cluster.config.update(params)

    def start_task(self, path, method="POST", **params):
        self.started.append((path if method == "POST" else f"{method} {path}", params))
        if path.endswith("/qemu") and self.cluster.config_after_start is not None:
            self.cluster.config = dict(self.cluster.config_after_start)
        if path.endswith("/qemu"):
            if self.cluster.taken:
                self.cluster.taken.pop(0)
                raise PveApiError(f"POST {path}: unable to create VM {params['vmid']} - VM already exists on node")
            if self.cluster.result is not None:
                ctime = params["archive"].rsplit("-", 1)[1]
                self.cluster.shell_.files[f"/run/abr/restore-9002-{ctime}.result.json"] = json.dumps(
                    self.cluster.result
                ).encode()
            return UPID
        return START_UPID

    def wait_task(self, upid, *, on_log=None, should_stop=None, log_start=0):
        if upid != UPID:
            self.cluster.other_tasks.append(upid)
            return {"status": "stopped", "exitstatus": "OK"}
        self.followed.append({"upid": upid, "log_start": log_start})
        for line in self.cluster.log:
            on_log(line)
        self.cluster.now += self.cluster.silent_for
        if self.cluster.stop_during_task or self.cluster.silent_for:
            self.cluster.stopped_by_task = should_stop()
        for line in self.cluster.log_after_stop if self.cluster.stopped_by_task else []:
            on_log(line)
        if self.cluster.lost is not None:
            raise self.cluster.lost
        return self.cluster.status

    def task_status(self, upid):
        if isinstance(self.cluster.task_now, Exception):
            raise self.cluster.task_now
        return dict(self.cluster.task_now)


class FakeCluster:
    def __init__(self, status: dict | None = None) -> None:
        self.access = PveAccess(
            host="pve1.example.com",
            token_id="abr@pve!altastor-inv1",
            token_secret="t",
            ssh_key="k",
            nodes=[
                {"name": NODE, "address": "pve1.example.com", "host_keys": []},
                {"name": "node2", "address": "pve2.example.com", "host_keys": []},
            ],
        )
        self.shell_ = FakeShell()
        self.api = FakeApi(self)
        self.result: dict | None = {"run_id": "task-9", "status": "ok", "warnings": []}
        self.status = status or {"status": "stopped", "exitstatus": "OK"}
        self.log = [
            "INFO: serving drive-scsi0 from a chain of 3 backups at /dev/nbd0",
            "importing drive 'drive-scsi0' from '/dev/nbd0'",
            "transferred 5.0 GiB of 5.0 GiB (100.00%)",
        ]
        self.next_ids = ["120", "121", "122"]
        self.taken: list[str] = []
        self.storages = {"local-lvm": {"storage": "local-lvm", "active": 1}, "local-zfs": {"active": 1}}
        self.node_bridges = ["vmbr0", "vmbr1"]
        self.hidden_bridges: dict[str, str] = {}
        self.state = "running"
        self.config = dict(CONFIG)
        self.config_after_start: dict | None = None
        self.puts: list[tuple[str, dict]] = []
        self.refused: dict[str, set] = {}
        self.located = {"vmid": 9002, "node": NODE, "name": "web", "status": "running"}
        self.stop_during_task = False
        self.stopped_by_task = None
        # How long the task has written nothing after its log lines, by a clock of the test's own
        self.silent_for = 0.0
        self.log_after_stop: list[str] = []
        self.now = 0.0
        self.lost: Exception | None = None
        self.task_now: dict | Exception = {"status": "running"}
        self.other_tasks: list[str] = []
        self.destroyed: list[tuple] = []
        self.pve_tasks: list[dict] = []
        self.task_logs: dict[str, list[str]] = {}
        self.task_queries: list[dict] = []
        self.named: dict[str, list[dict]] = {}
        self.name_queries: list[str] = []
        self.replication: list[dict] | Exception = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def cluster_status(self):
        return [
            {"type": "node", "name": NODE, "online": 1},
            {"type": "node", "name": "node2", "online": 0},
        ]

    def next_vm_id(self):
        return self.next_ids.pop(0)

    def vms_named(self, name):
        self.name_queries.append(name)
        return [vm for key, vms in self.named.items() if key.lower() == name.lower() for vm in vms]

    def image_storages(self, node):
        return self.storages

    def bridges(self, node):
        return list(self.node_bridges)

    def bridge_use_refused(self, bridge):
        if bridge in self.hidden_bridges:
            return self.hidden_bridges[bridge], f"/sdn/zones/localnetwork/{bridge}"
        return None

    def locate_vm(self, vmid):
        return dict(self.located)

    def vm_config(self, node, vmid):
        return dict(self.config)

    def vm_state(self, node, vmid):
        state, self.state = self.state, "stopped"
        return state

    def shell(self, node):
        return self.shell_


class SessionTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        parent = None
        for position, (point_id, task, modes) in enumerate(CHAIN):
            path = folder / f"{task}.json"
            path.write_text(json.dumps(_manifest(task, modes)))
            BACKUPS[point_id] = {
                "id": point_id,
                "parent_point_id": parent,
                "created_at": f"2026-11-1{5 + position}T21:00:00Z",
                "repository_id": "repo-s3",
                "artifact": {"manifest_path": str(path)},
            }
            parent = point_id
        HYPERVISORS["inv-1"] = {"id": "inv-1", "kind": "proxmox-ve", "name": "PVE-Cluster"}
        REPOSITORIES["repo-s3"] = S3
        for table in (BACKUPS, HYPERVISORS, REPOSITORIES):
            self.addCleanup(table.clear)
        self.progress: list[dict] = []
        self.rescans: list[str] = []
        self.enterContext(
            patch.object(pve_restore, "ensure_package", lambda shell, node, package, progress, warn=None: "0.1.1")
        )
        self.enterContext(patch.object(pve_restore, "package_path", lambda: None))
        self.enterContext(patch.object(pve_restore.time, "sleep", lambda seconds: None))
        # The points keep their manifests as manifest.json files, as sessions of 26.11 did, and the repository has no
        # manifest.abrm. The disk tool is not asked: it would wait seconds for an S3 endpoint that does not exist.
        self.enterContext(patch.object(session_manifests, "load_metadata", side_effect=MetadataNotFound("none")))
        self.enterContext(
            patch.object(
                inventory_admin, "schedule_inventory_discovery", lambda inventory, force: self.rescans.append(inventory)
            )
        )
        self.enterContext(patch.dict("os.environ", ENV))
        self.bucket_reply: S3Reply | None = None
        self.enterContext(patch("python.srv.core.s3_diagnosis.ask_bucket", lambda config: self.bucket_reply))

    def run_session(self, cluster: FakeCluster, parameters: dict | None = None, result: dict | None = None) -> dict:
        task = {
            "id": "task-9",
            "task_type": "restore",
            "hypervisor_id": "inv-1",
            "parameters": {
                "point_id": "point-c",
                "repository_id": "repo-s3",
                "restore_mode": "new_vm",
                "target_host_name": NODE,
                "target_datastore_name": "local-lvm",
                "target_vm_name": "web-restored",
                **(parameters or {}),
            },
            "result": result or {},
        }
        with patch.object(pve_restore.PveNode, "from_record", return_value=cluster):
            return run_pve_restore(task, progress_callback=self.progress.append)

    def add_physical_disk(self) -> None:
        """The VM gets a physical disk, which vzdump backs up in every session like the others."""
        for point_id, task, modes in CHAIN:
            path = Path(BACKUPS[point_id]["artifact"]["manifest_path"])
            manifest = json.loads(path.read_text())
            manifest["disks"].append(
                {
                    **_disk("scsi0", task, modes["scsi0"]),
                    "index": 4,
                    "drive": "scsi10",
                    "disk_label": "scsi10",
                    "datastore_path": "/dev/disk/by-id/ata-disk-1",
                    "storage": "",
                    "abr_backup_name": "scsi10",
                }
            )
            manifest["vm_config"][
                "guest_config"
            ] += "scsi10: /dev/disk/by-id/ata-disk-1,size=5G\n#qmdump#map:scsi10:drive-scsi10::raw:\n"
            path.write_text(json.dumps(manifest))

    def runs(self) -> list[dict]:
        return [item["pve_run"] for item in self.progress if "pve_run" in item]

    def messages(self) -> list[str]:
        return [str(item.get("message")) for item in self.progress if item.get("message")]

    def test_a_restore_to_a_new_vm_writes_the_run_file_and_starts_the_restore_with_new_macs(self):
        outcome = self.run_session(cluster := FakeCluster(), {"encryption_key": "secret-key"})
        archive = f"backup/9002/qemu-{point_ctime(BACKUPS['point-c'])}"
        path, params = cluster.api.started[0]
        self.assertEqual(path, f"/nodes/{NODE}/qemu")
        self.assertEqual(params, {"vmid": "120", "archive": f"abr:{archive}", "unique": 1})
        run = cluster.shell_.written[f"/run/abr/restore-9002-{point_ctime(BACKUPS['point-c'])}.json"]
        self.assertEqual((run["archive"], run["target_vmid"], run["run_id"]), (archive, 120, "task-9"))
        self.assertEqual(run["repository"]["path"], "pve/web")
        self.assertEqual(run["disks"]["drive-scsi0"]["chain"], ["task-a/scsi0", "task-b/scsi0", "task-c/scsi0"])
        self.assertEqual(run["disks"]["drive-tpmstate0-backup"]["chain"], ["task-c/tpmstate0"])
        self.assertNotIn("secrets", run)
        self.assertEqual(
            cluster.shell_.offered,
            {f"restore-9002-{point_ctime(BACKUPS['point-c'])}": {"secret_key": "s3-secret", "key": "secret-key"}},
        )
        self.assertTrue(cluster.shell_.offers[0].closed)
        self.assertIn("name: web-restored", run["guest_config"].splitlines())
        self.assertEqual(run["firewall_config"], "[OPTIONS]\nenable: 1\n")
        self.assertEqual(
            (outcome["target_vm_id"], outcome["target_vm_name"], outcome["target_host_name"]),
            ("120", "web-restored", NODE),
        )
        self.assertEqual(outcome["power_state"], "stopped")
        self.assertEqual(outcome["pve_run"]["upid"], UPID)
        self.assertTrue(outcome["pve_run"]["restore_ok"])
        self.assertIn(f"/run/abr/restore-9002-{point_ctime(BACKUPS['point-c'])}.result.json", cluster.shell_.removed)
        self.assertEqual(self.rescans, ["inv-1"])
        self.assertIn("drive-scsi0: serving a chain of 3 backups at /dev/nbd0", self.messages())

    def test_the_log_and_the_result_say_when_the_backup_was_taken_and_when_it_was_copied(self):
        copied = BACKUPS["point-c"]["created_at"]
        first, second = "2026-11-16T21:00:00Z", "2026-11-17T08:00:00Z"
        for source, mode, taken, end in (
            (None, "new_vm", copied, " as new VM web-restored"),
            ({"created_at": first}, "new_vm", first, f" (copied {copied}) as new VM web-restored"),
            ({"created_at": second, "taken_at": first}, "new_vm", first, f" (copied {copied}) as new VM web-restored"),
            ({"created_at": first}, "in_place", first, f" (copied {copied}), replacing VM 9002"),
        ):
            with self.subTest(source=source, mode=mode):
                self.progress.clear()
                BACKUPS["point-c"]["copy_source"] = source
                outcome = self.run_session(FakeCluster(), {"restore_mode": mode})
                label = "In-place" if mode == "in_place" else "Out-of-place"
                self.assertIn(f"{label} recovery of web (9002) from restore point point-c taken {taken}{end}", self.messages())
                self.assertEqual(outcome["restore_point_created_at"], taken)

    def test_the_restore_reads_and_writes_what_its_backups_hold(self):
        for point_id, _task, _modes in CHAIN:
            path = Path(BACKUPS[point_id]["artifact"]["manifest_path"])
            manifest = json.loads(path.read_text())
            for disk in manifest["disks"]:
                disk.update(logical_bytes=3 << 20, stored_bytes=1 << 20)
            path.write_text(json.dumps(manifest))
        outcome = self.run_session(FakeCluster())
        self.assertEqual((outcome["processed_bytes"], outcome["transferred_bytes"]), (7 << 20, 21 << 20))
        finalize = [item for item in self.progress if item.get("stage") == "finalize"][-1]
        self.assertEqual((finalize["processed_bytes"], finalize["transferred_bytes"]), (7 << 20, 21 << 20))

    def test_a_restore_from_backups_without_sizes_counts_the_disk_capacities(self):
        outcome = self.run_session(FakeCluster())
        self.assertEqual((outcome["processed_bytes"], outcome["transferred_bytes"]), (sum(SIZES.values()),) * 2)

    def test_disks_and_adapters_go_where_the_restore_maps_them(self):
        cluster = FakeCluster()
        self.run_session(
            cluster,
            {
                "disk_datastore_map": [{"index": 1, "target_datastore": "local-zfs"}],
                "network_adapter_map": [{"index": 0, "target_network": "vmbr1"}],
                "connect_nics": False,
            },
        )
        config = next(iter(cluster.shell_.written.values()))["guest_config"].splitlines()
        self.assertIn("#qmdump#map:scsi0:drive-scsi0:local-zfs:raw:", config)
        self.assertIn("#qmdump#map:efidisk0:drive-efidisk0:local-lvm:raw:", config)
        self.assertIn("net0: virtio=BC:24:11:00:00:01,bridge=vmbr1,firewall=1,link_down=1", config)

    def test_an_id_another_vm_took_meanwhile_is_skipped(self):
        cluster = FakeCluster()
        cluster.taken = ["120"]
        outcome = self.run_session(cluster)
        self.assertEqual([params["vmid"] for _path, params in cluster.api.started], ["120", "121"])
        self.assertEqual(outcome["target_vm_id"], "121")

    def test_the_vm_starts_afterwards_when_asked(self):
        cluster = FakeCluster()
        outcome = self.run_session(cluster, {"power_on": True})
        self.assertEqual(cluster.api.started[1][0], f"/nodes/{NODE}/qemu/120/status/start")
        self.assertEqual(outcome["power_state"], "running")

    def test_a_failed_restore_removes_the_vm_it_created_and_says_why(self):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "drive-scsi0: S3 bucket 'b' is not accessible"})
        cluster.result = {"run_id": "task-9", "status": "error", "error": "serving drive-scsi0 failed"}
        cluster.log = [
            "error before or during data restore, some or all disks were not completely restored. VM 120 state is NOT "
            "cleaned up.",
            "TASK ERROR: drive-scsi0: S3 bucket 'b' is not accessible",
        ]
        with self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn(
            "The restore to VM 120 on node node1 failed: drive-scsi0: S3 bucket 'b' is not accessible. VM 120 the "
            "restore had created was removed",
            message,
        )
        self.assertIn("VM 120 the restore had created was removed", message)
        self.assertEqual(
            cluster.api.started[-1], (f"DELETE /nodes/{NODE}/qemu/120", {"purge": 1, "destroy-unreferenced-disks": 1})
        )

    def stalled_restore(self, cluster: FakeCluster) -> str:
        """The message of a restore whose copy stands still at 28%, until the server stops its task."""
        cluster.status = {"status": "stopped", "exitstatus": "unexpected status"}
        cluster.log = [
            "INFO: serving drive-scsi0 from a chain of 3 backups at /dev/nbd0",
            "importing drive 'drive-scsi0' from '/dev/nbd0'",
            "transferred 1.4 GiB of 5.0 GiB (28.00%)",
        ]
        cluster.silent_for = 900.0
        watched = functools.partial(RestoreLog, clock=lambda: cluster.now)
        with (
            patch.object(pve_restore, "RestoreLog", watched),
            patch.object(pve_restore, "verify_disk_tool_backup") as verified,
            self.assertRaises(PveRestoreError) as caught,
        ):
            self.run_session(cluster)
        self.assertTrue(cluster.stopped_by_task)
        verified.assert_not_called()
        return str(caught.exception)

    def test_a_restore_whose_copy_stands_still_is_stopped_and_its_vm_removed(self):
        cluster = FakeCluster()
        message = self.stalled_restore(cluster)
        self.assertIn(
            "The restore to VM 120 on node node1 failed: PVE made no progress copying drive-scsi0 for 900 s with 28% of "
            "it done, so it was stopped. Check repository S3, the network between it and node1, and the storage "
            "the disk goes to (local-lvm). If they are only slow, raise BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS. "
            "VM 120 the restore had created was removed",
            message,
        )
        self.assertEqual(self.removals(cluster), [f"DELETE /nodes/{NODE}/qemu/120"])
        self.assertIn(
            "PVE made no progress copying drive-scsi0 for 900 s with 28% of it done; stopping the restore task",
            self.messages(),
        )

    def test_a_copy_that_stands_still_since_the_node_lost_the_repository_says_so(self):
        cluster = FakeCluster()
        with patch.object(pve_restore, "lost_repository", return_value=("node node1 lost repository repo-s3", False)):
            message = self.stalled_restore(cluster)
        self.assertIn("so it was stopped. node node1 lost repository repo-s3. VM 120", message)

    def test_the_read_error_a_stopped_copy_ends_with_is_not_its_cause(self):
        cluster = FakeCluster()
        cluster.log_after_stop = ["qemu-img: error while reading at byte 1503238553: Input/output error"]
        message = self.stalled_restore(cluster)
        self.assertIn("PVE made no progress copying drive-scsi0 for 900 s with 28% of it done, so it was stopped", message)
        self.assertNotIn("could not read disk", message)

    def test_the_session_keeps_which_disk_is_copied_for_a_restart_of_the_server(self):
        self.run_session(FakeCluster())
        self.assertIn("drive-scsi0", [run.get("copying") for run in self.runs()])

    def lost_restore(self, now: dict | Exception) -> tuple[FakeCluster, str]:
        """A restore whose following gave up while PVE says this of its task."""
        cluster = FakeCluster()
        cluster.lost = PveTaskLost(
            f"Lost the PVE API while following task {UPID} for 900s: GET /nodes/node1/tasks: Connection refused",
            upid=UPID,
            status=595,
        )
        cluster.task_now = now
        with self.assertLogs("python.srv.plugins.pve.pve_restore", "ERROR"):
            with self.assertRaises(PveRestoreError) as caught:
                self.run_session(cluster)
        return cluster, str(caught.exception)

    def removals(self, cluster: FakeCluster) -> list[str]:
        return [path for path, _params in cluster.api.started if path.startswith("DELETE")]

    def test_a_restore_on_its_own_storage_reads_its_archive_and_run_files_by_its_name(self):
        cluster = FakeCluster()
        cluster.shell_.own_storages = True
        cluster.result["storage"] = "abr-inv1"
        original = cluster.api.start_task

        def start_task(path, method="POST", **params):
            upid = original(path, method, **params)
            if path.endswith("/qemu"):
                # The provider names its result file after its storage.
                for name in [name for name in cluster.shell_.files if name.startswith("/run/abr/restore-9002-")]:
                    cluster.shell_.files[name.replace(".result.json", "-abr-inv1.result.json")] = cluster.shell_.files.pop(name)
            return upid

        cluster.api.start_task = start_task
        self.run_session(cluster)
        self.assertEqual(cluster.shell_.storages_added, ["abr-inv1"])
        created = [params for path, params in cluster.api.started if path.endswith("/qemu")]
        self.assertTrue(created[0]["archive"].startswith("abr-inv1:backup/9002/qemu-"))
        written = [name for name in cluster.shell_.written if name.startswith("/run/abr/restore-9002-")]
        self.assertTrue(written and all(name.endswith("-abr-inv1.json") for name in written))

    def test_a_restore_that_lost_its_running_task_leaves_the_vm_to_it_and_names_the_task(self):
        cluster, message = self.lost_restore({"status": "running"})
        self.assertIn(
            f"Restore task {UPID} still runs on node {NODE}: VM 120 is left to it; check the task, and remove the VM "
            "if the restore fails",
            message,
        )
        self.assertEqual(self.removals(cluster), [])

    def test_a_restore_whose_lost_task_ended_well_keeps_the_vm(self):
        cluster, message = self.lost_restore({"status": "stopped", "exitstatus": "OK"})
        self.assertIn(
            f"Restore task {UPID} on node {NODE} ended OK after this session lost it: VM 120 is restored, but AltaStor "
            "did not check it",
            message,
        )
        self.assertEqual(self.removals(cluster), [])

    def test_a_restore_whose_lost_task_failed_removes_the_vm_as_before(self):
        cluster, message = self.lost_restore({"status": "stopped", "exitstatus": "copy failed"})
        self.assertIn("VM 120 the restore had created was removed", message)
        self.assertEqual(self.removals(cluster), [f"DELETE /nodes/{NODE}/qemu/120"])

    def test_a_restore_whose_lost_task_pve_cannot_tell_about_leaves_the_vm(self):
        cluster, message = self.lost_restore(PveApiError("GET /nodes/node1/tasks: Service Unavailable", status=503))
        self.assertIn(
            f"Restore task {UPID} on node {NODE} may still run, and PVE could not tell (GET /nodes/node1/tasks: "
            "Service Unavailable): VM 120 is left as it is; check the task, and remove the VM if the restore fails",
            message,
        )
        self.assertEqual(self.removals(cluster), [])

    def _copy_failure(self) -> FakeCluster:
        cluster = FakeCluster({"status": "stopped", "exitstatus": "copy failed: command '/usr/bin/qemu-img convert -p -n -f raw -O raw -- /dev/nbd0 zeroinit:/dev/zvol/x' failed: exit code 1"})
        cluster.result = {"run_id": "task-9", "status": "error", "error": "copy failed"}
        cluster.log = ["TASK ERROR: copy failed: command '/usr/bin/qemu-img convert ...' failed: exit code 1"]
        return cluster

    def test_a_copy_that_failed_on_damaged_data_says_the_backup_is_damaged(self):
        cluster = self._copy_failure()
        damaged = pve_restore.DiskToolCorruptBackup("CRC32C mismatch for restored chunk 0!", corrupt_ranges=1, data_ranges=40)
        with patch.object(pve_restore, "verify_disk_tool_backup", side_effect=damaged) as verified, self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn("failed: the backup data is damaged: backup", message)
        self.assertIn("fails its CRC32C check (1 of 40 data ranges; CRC32C mismatch for restored chunk 0!)", message)
        self.assertIn("PVE reported: copy failed", message)
        self.assertIn("VM 120 the restore had created was removed", message)
        verified.assert_called_once()

    def test_a_copy_that_failed_on_a_missing_data_object_names_it_without_a_checksum(self):
        cluster = self._copy_failure()
        missing = "The data object 'site/job/103/task/scsi0.abrd' is missing from bucket 'bucket-a': S3 answers that the key does not exist"
        unread = pve_restore.DiskToolCorruptBackup(missing, corrupt_ranges=8, data_ranges=8, unread_object=True)
        with patch.object(pve_restore, "verify_disk_tool_backup", side_effect=unread), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn("failed: the backup data cannot be read: backup", message)
        self.assertIn(missing, message)
        self.assertNotIn("CRC32C", message)

    def test_a_copy_that_failed_on_data_the_repository_did_not_give_names_the_read_error(self):
        cluster = self._copy_failure()
        unread = pve_restore.DiskToolUnreadData("3 of its 8 data ranges could not be read (Host is down)")
        with patch.object(pve_restore, "verify_disk_tool_backup", side_effect=unread), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn("failed: the backup data cannot be read: backup", message)
        self.assertIn("could not be read (Host is down)", message)
        self.assertNotIn("damaged", message)

    def _interrupted_copy(self, *qemu_img: str, drive: str = "drive-scsi0") -> FakeCluster:
        cluster = self._copy_failure()
        cluster.log = [
            f"INFO: serving {drive} from a chain of 3 backups at /dev/nbd0",
            f"importing drive '{drive}' from '/dev/nbd0'",
            *qemu_img,
            *cluster.log,
        ]
        return cluster

    def _failed_restore(self, cluster: FakeCluster, **verified) -> str:
        with patch.object(pve_restore, "verify_disk_tool_backup", **verified), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        return str(caught.exception)

    def test_a_copy_that_could_not_read_names_the_loss_after_the_repository_is_back(self):
        message = self._failed_restore(
            self._interrupted_copy(
                "qemu-img: error while reading at byte 8388608: Input/output error",
                "qemu-img: error while reading at byte 4194304: Input/output error",
            )
        )

        self.assertIn(
            "failed: the backup data is whole; node node1 could not read disk scsi0 from repository S3 during the copy "
            "(Input/output error) but reaches it again now, so it may have lost it for a while. See the log "
            "nbdkit wrote then, /var/log/abr/nbdkit-120-drive-scsi0-*.log on that node, for the reason. PVE reported: copy failed: command",
            message,
        )
        self.assertIn("VM 120 the restore had created was removed", message)

    def test_a_copy_that_could_not_read_names_its_log_when_the_node_cannot_be_asked(self):
        cluster = self._interrupted_copy("qemu-img: error while reading at byte 0: Input/output error")
        cluster.shell_.unreachable = [None, pve_restore.SshError("connection reset")]
        message = self._failed_restore(cluster, side_effect=pve_restore.StorageToolError("no access"))

        self.assertIn("failed: node node1 could not read disk scsi0 from repository S3 during the copy (Input/output error). See the log nbdkit wrote then", message)
        self.assertNotIn("again", message)
        self.assertNotIn("whole", message)

    def test_a_copy_that_could_not_write_names_the_target_storage_and_not_the_repository(self):
        cluster = self._interrupted_copy("qemu-img: error while writing at byte 20971520: No space left on device")
        message = self._failed_restore(cluster)

        self.assertIn(
            "failed: the backup data is whole; node node1 could not write disk scsi0 to storage local-lvm (No space left "
            "on device). PVE reported: copy failed",
            message,
        )
        self.assertNotIn("repository", message)
        self.assertNotIn("nbdkit-", message)

    def test_a_full_target_is_named_even_when_the_node_lost_the_repository(self):
        cluster = self._interrupted_copy("qemu-img: error while writing at byte 20971520: No space left on device")
        cluster.shell_.unreachable = [None, "Timeout was reached"]
        message = self._failed_restore(cluster)

        self.assertIn("node node1 could not write disk scsi0 to storage local-lvm (No space left on device)", message)
        self.assertNotIn("lost repository", message)

    def test_an_in_place_copy_that_could_not_read_keeps_its_note(self):
        cluster = self._interrupted_copy("qemu-img: error while reading at byte 0: Input/output error")
        cluster.state = "stopped"
        cluster.config_after_start = {"memory": "128", "meta": "rtime=1"}
        with patch.object(pve_restore, "verify_disk_tool_backup"), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        message = str(caught.exception)

        self.assertIn("node node1 could not read disk scsi0 from repository S3", message)
        self.assertIn("/var/log/abr/nbdkit-9002-drive-scsi0-*.log", message)
        self.assertIn("PVE had removed the drives of web (9002)", message)

    def test_a_lost_repository_and_damaged_data_come_before_the_error_of_the_copy(self):
        line = "qemu-img: error while reading at byte 0: Input/output error"
        lost = self._interrupted_copy(line)
        lost.shell_.unreachable = [None, "Timeout was reached"]
        self.assertIn("node node1 lost repository S3", self._failed_restore(lost))
        damaged = pve_restore.DiskToolCorruptBackup("CRC32C mismatch for restored chunk 0!", corrupt_ranges=1, data_ranges=40)
        message = self._failed_restore(self._interrupted_copy(line), side_effect=damaged)
        self.assertIn("failed: the backup data is damaged", message)
        self.assertNotIn("could not read disk", message)

    def test_the_first_error_of_the_disk_being_copied_counts(self):
        log = RestoreLog({"drive-scsi0": 1, "drive-tpmstate0-backup": 1}, lambda *args, **kwargs: None)
        for line in (
            "importing drive 'drive-scsi0' from '/dev/nbd0'",
            "transferred 1.0 GiB of 1.0 GiB (100.00%)",
            "importing drive 'drive-tpmstate0-backup' from '/dev/nbd0'",
            "qemu-img: error while reading block status at byte 7: Input/output error",
            "qemu-img: error while writing at byte 9: No space left on device",
        ):
            log.line(line)
        self.assertEqual(log.copy_error, pve_restore.CopyError("drive-tpmstate0-backup", True, "Input/output error"))
        self.assertEqual(log.errors, [])
        text = pve_restore.interrupted_copy(log.copy_error, NODE, "120", "S3", {}, reachable=False)
        self.assertIn("disk tpmstate0 from", text)
        self.assertIn("/var/log/abr/nbdkit-120-drive-tpmstate0-backup-*.log", text)
        written = pve_restore.CopyError("drive-tpmstate0-backup", False, "No space left on device")
        self.assertIn("disk tpmstate0 to storage zfs", pve_restore.interrupted_copy(written, NODE, "120", "S3", {"tpmstate0": "zfs"}, reachable=True))

    def test_an_error_whose_disk_is_not_known_names_every_log_of_the_vm(self):
        text = pve_restore.interrupted_copy(pve_restore.CopyError("", True, "Input/output error"), NODE, "120", "S3", {}, reachable=True)
        self.assertIn("could not read a disk from", text)
        self.assertIn("/var/log/abr/nbdkit-120-*-*.log", text)
        text = pve_restore.interrupted_copy(pve_restore.CopyError("", False, "Input/output error"), NODE, "120", "S3", {}, reachable=True)
        self.assertEqual(text, "node node1 could not write a disk to its new volume (Input/output error)")

    def test_a_copy_that_failed_on_intact_data_keeps_pves_reason(self):
        cluster = self._copy_failure()
        with patch.object(pve_restore, "verify_disk_tool_backup") as verified, self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        self.assertNotIn("damaged", str(caught.exception))
        self.assertNotIn("lost repository", str(caught.exception))
        self.assertIn("failed: copy failed: command", str(caught.exception))
        verified.assert_called()
        self.assertEqual(len(cluster.shell_.checked), 2)

    def test_a_failure_that_is_not_the_copy_checks_no_data(self):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "drive-scsi0: S3 bucket 'b' is not accessible"})
        cluster.result = {"run_id": "task-9", "status": "error", "error": "serving drive-scsi0 failed"}
        with patch.object(pve_restore, "verify_disk_tool_backup") as verified, self.assertRaises(PveRestoreError):
            self.run_session(cluster)
        verified.assert_not_called()
        self.assertEqual(len(cluster.shell_.checked), 1)

    def test_a_copy_cut_off_from_the_repository_names_the_lost_repository(self):
        cluster = self._copy_failure()
        cluster.shell_.unreachable = [None, "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: curlCode: 28, Timeout was reached"]
        with patch.object(pve_restore, "verify_disk_tool_backup") as verified, self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn(
            "failed: the backup data is whole; node node1 lost repository S3 during the copy: S3 bucket 'backups' is "
            "not accessible at endpoint http://s3.example.com:9000: curlCode: 28, Timeout was reached. PVE reported: "
            "copy failed: command",
            message,
        )
        self.assertIn("VM 120 the restore had created was removed", message)
        self.assertEqual(len(cluster.shell_.checked), 2)
        self.assertEqual(cluster.shell_.checked[-1][1], {"secret_key": "s3-secret"})
        self.assertIn("PVE could not copy the backup data; checking that node node1 still reaches repository S3", self.messages())
        verified.assert_called()

    def test_an_smb_share_cut_off_during_the_copy_is_named_and_gets_only_its_password(self):
        cluster = self._copy_failure()
        REPOSITORIES["repo-s3"] = {"id": "repo-s3", "name": "NAS", "type": "smb", "server": "192.0.2.10", "share": "abr-repo$"}
        smb = {"mode": "file", "folder": "pve", "path": "web", "smb": {"share": "//192.0.2.10/abr-repo$", "username": "abr"}}
        secrets = {"smb_password": "share-secret", "encryption_key": "key-secret"}
        cluster.shell_.unreachable = [
            None,
            (
                "mounting //192.0.2.10/abr-repo$ failed: mount error(115): could not connect to 192.0.2.10; Unable to "
                "find suitable address."
            ),
        ]
        with (
            patch.object(pve_restore, "node_repository", return_value=(smb, secrets)),
            patch.object(pve_restore, "verify_disk_tool_backup"),
            self.assertRaises(PveRestoreError) as caught,
        ):
            self.run_session(cluster)
        self.assertIn(
            "failed: the backup data is whole; node node1 lost repository NAS during the copy: mounting "
            "//192.0.2.10/abr-repo$ failed: mount error(115): could not connect to 192.0.2.10; Unable to find suitable "
            "address. PVE reported: copy failed",
            str(caught.exception),
        )
        self.assertEqual(cluster.shell_.checked[-1][1], {"smb_password": "share-secret"})

    def test_a_share_whose_host_account_is_refused_is_not_called_lost(self):
        cluster = self._copy_failure()
        REPOSITORIES["repo-s3"] = {"id": "repo-s3", "name": "NAS", "type": "smb", "server": "192.0.2.10", "share": "abr-repo$"}
        smb = {"mode": "file", "folder": "pve", "path": "web", "smb": {"share": "//192.0.2.10/abr-repo$", "username": "abr"}}
        cluster.shell_.unreachable = [None, "mounting //192.0.2.10/abr-repo$ failed: mount error(13): Permission denied"]
        refused = "the file server refuses the host account abr-hosts (NT_STATUS_LOGON_FAILURE)"
        with (
            patch.object(pve_restore, "node_repository", return_value=(smb, {"smb_password": "share-secret"})),
            patch.object(pve_restore, "repository_access_cause", return_value=refused) as asked,
            patch.object(pve_restore, "verify_disk_tool_backup"),
            self.assertRaises(PveRestoreError) as caught,
        ):
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn(
            "failed: the backup data is whole; node node1 cannot reach repository NAS: mounting //192.0.2.10/abr-repo$ "
            f"failed: mount error(13): Permission denied. The cause: {refused}. PVE reported: copy failed",
            message,
        )
        self.assertNotIn("lost repository", message)
        self.assertEqual(asked.call_args.kwargs, {"writes": False})

    def test_an_s3_key_refused_during_the_copy_is_named_as_at_the_start(self):
        cluster = self._copy_failure()
        cluster.shell_.unreachable = [
            None,
            (
                "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: No response body.. Create "
                "the bucket or enable bucket auto-creation."
            ),
        ]
        self.bucket_reply = S3Reply(403, "InvalidAccessKeyId", "The Access Key Id you provided does not exist", "")
        with patch.object(pve_restore, "verify_disk_tool_backup"), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn(
            "failed: the backup data is whole; node node1 cannot use repository S3: The S3 server at "
            "http://s3.example.com:9000 does not know the access key 'abr-dev'. Check the access key. If the key was "
            'changed on the S3 server, give the repository the current one: abr repo edit --name "S3" --access-key '
            "<key> --secret-key. PVE reported: copy failed",
            message,
        )
        self.assertNotIn("lost repository", message)

    def test_the_create_bucket_advice_is_left_out_of_a_lost_repository(self):
        cluster = self._copy_failure()
        cluster.shell_.unreachable = [
            None,
            (
                "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: curlCode: 28, Timeout was "
                "reached. Create the bucket or enable bucket auto-creation."
            ),
        ]
        with patch.object(pve_restore, "verify_disk_tool_backup"), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        self.assertIn("curlCode: 28, Timeout was reached. PVE reported: copy failed", str(caught.exception))
        self.assertNotIn("Create the bucket", str(caught.exception))

    def test_a_node_that_still_reaches_data_not_checked_keeps_pves_reason_alone(self):
        cluster = self._copy_failure()
        with (
            patch.object(pve_restore, "verify_disk_tool_backup", side_effect=pve_restore.StorageToolError("no access")),
            self.assertRaises(PveRestoreError) as caught,
        ):
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn("failed: copy failed: command", message)
        self.assertNotIn("whole", message)
        self.assertNotIn("lost repository", message)

    def test_a_place_is_taken_as_named_only_as_a_whole_word(self):
        self.assertTrue(pve_restore._names("S3 bucket 's3' is not accessible at endpoint http://s3.example.com", "s3"))
        self.assertFalse(pve_restore._names("not accessible at endpoint http://s3.example.com", "s3"))
        self.assertFalse(pve_restore._names("abr-pve-backup could not open it", "backup"))
        self.assertFalse(pve_restore._names("anything", ""))

    def test_a_lost_repository_with_data_not_checked_does_not_call_it_whole(self):
        cluster = self._copy_failure()
        cluster.shell_.unreachable = [None, "Timeout was reached"]
        with (
            patch.object(pve_restore, "verify_disk_tool_backup", side_effect=pve_restore.StorageToolError("no access")),
            self.assertRaises(PveRestoreError) as caught,
        ):
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertNotIn("whole", message)
        self.assertIn("failed: node node1 lost repository S3 (S3 bucket backups at endpoint http://s3.example.com:9000) during the copy: Timeout was reached. PVE reported: copy failed", message)

    def test_damaged_data_is_named_even_when_the_node_lost_the_repository(self):
        cluster = self._copy_failure()
        cluster.shell_.unreachable = [None, "Timeout was reached"]
        damaged = pve_restore.DiskToolCorruptBackup("CRC32C mismatch for restored chunk 0!", corrupt_ranges=1, data_ranges=40)
        with patch.object(pve_restore, "verify_disk_tool_backup", side_effect=damaged), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn("failed: the backup data is damaged: backup", message)
        self.assertNotIn("lost repository", message)

    def test_a_node_that_cannot_be_asked_keeps_pves_reason(self):
        cluster = self._copy_failure()
        cluster.shell_.unreachable = [None, pve_restore.SshError("connection reset")]
        with patch.object(pve_restore, "verify_disk_tool_backup"), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        message = str(caught.exception)
        self.assertIn("failed: copy failed: command", message)
        self.assertNotIn("lost repository", message)

    def test_an_smb_repository_is_named_by_its_share(self):
        place = pve_restore._repository_place({"mode": "file", "folder": "", "smb": {"share": "//192.0.2.10/abr-repo$"}})
        self.assertEqual(place, ("share //192.0.2.10/abr-repo$", ["//192.0.2.10/abr-repo$"]))

    def test_an_s3_repository_without_an_endpoint_is_named_by_its_region(self):
        place = pve_restore._repository_place({"mode": "s3", "folder": "backups", "s3": {"region": "eu-central-1"}})
        self.assertEqual(place[0], "S3 bucket backups in region eu-central-1")
        self.assertEqual(pve_restore._repository_place({"mode": "s3", "folder": "backups", "s3": {}})[0], "S3 bucket backups")

    def test_the_place_is_named_when_the_nodes_reason_leaves_part_of_it_out(self):
        cluster = self._copy_failure()
        cluster.shell_.unreachable = [None, "S3 bucket 'backups' is not accessible: Timeout was reached"]
        with patch.object(pve_restore, "verify_disk_tool_backup"), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        self.assertIn(
            "lost repository S3 (S3 bucket backups at endpoint http://s3.example.com:9000) during the copy: S3 bucket "
            "'backups' is not accessible: Timeout was reached",
            str(caught.exception),
        )

    def test_a_node_helper_too_old_to_check_keeps_pves_reason(self):
        cluster = self._copy_failure()
        cluster.shell_.unreachable = [None, NodeHelperUnsupported("too old to check a repository")]
        with patch.object(pve_restore, "verify_disk_tool_backup"), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        self.assertIn("failed: copy failed: command", str(caught.exception))
        self.assertNotIn("lost repository", str(caught.exception))

    def test_a_repository_the_node_cannot_be_given_keeps_pves_reason(self):
        cluster = self._copy_failure()
        real = pve_restore.node_repository
        calls = []

        def node_repository(*args):
            calls.append(args)
            if len(calls) > 1:
                raise pve_restore.PveBackupError("S3 repository S3 has no access key of its own")
            return real(*args)

        with (
            patch.object(pve_restore, "node_repository", side_effect=node_repository),
            patch.object(pve_restore, "verify_disk_tool_backup"),
            self.assertRaises(PveRestoreError) as caught,
        ):
            self.run_session(cluster)
        self.assertEqual(len(calls), 2)
        self.assertIn("failed: copy failed: command", str(caught.exception))
        self.assertIn("VM 120 the restore had created was removed", str(caught.exception))

    def test_an_in_place_copy_cut_off_from_the_repository_keeps_its_note(self):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "copy failed: command '/usr/bin/qemu-img convert -p -n -f raw -O raw -- /dev/nbd0 zeroinit:/dev/zvol/x' failed: exit code 1"})
        cluster.state = "stopped"
        cluster.config.update(agent="1", description="the web server", smbios1="uuid=1234", boot="order=scsi0;net0")
        cluster.config_after_start = {"memory": "128", "meta": "rtime=1"}
        cluster.shell_.unreachable = [None, "Timeout was reached."]
        with patch.object(pve_restore, "verify_disk_tool_backup"), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        message = str(caught.exception)
        self.assertIn("failed: the backup data is whole; node node1 lost repository S3 (S3 bucket backups at endpoint http://s3.example.com:9000) during the copy: Timeout was reached. PVE reported: copy failed", message)
        self.assertIn("PVE had removed the drives of web (9002) and replaced its configuration", message)

    def test_a_restore_followed_again_after_a_restart_names_the_lost_repository(self):
        cluster = self._copy_failure()
        ctime = point_ctime(BACKUPS["point-c"])
        cluster.shell_.files[f"/run/abr/restore-9002-{ctime}.result.json"] = json.dumps(cluster.result).encode()
        earlier = {
            "pve_run": {
                "kind": "restore",
                "upid": UPID,
                "node": NODE,
                "target_vmid": "120",
                "created_vm": True,
                "ctime": ctime,
                "run_id": "task-9",
                "storages": {"scsi0": "local-lvm"},
                "log_lines": 40,
            }
        }
        cluster.named["web-restored"] = [{"vmid": "120", "node": NODE}]
        cluster.shell_.unreachable = ["Timeout was reached"]
        with patch.object(pve_restore, "verify_disk_tool_backup"), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster, result=earlier)
        self.assertEqual(cluster.api.followed, [{"upid": UPID, "log_start": 40}])
        self.assertNotIn(f"/nodes/{NODE}/qemu", [path for path, _ in cluster.api.started])
        self.assertEqual(len(cluster.shell_.checked), 1)
        self.assertIn("the backup data is whole; node node1 lost repository S3", str(caught.exception))

    def test_a_check_that_cannot_run_keeps_pves_reason(self):
        cluster = self._copy_failure()
        with (
            patch.object(pve_restore, "verify_disk_tool_backup", side_effect=pve_restore.StorageToolError("no access")),
            self.assertRaises(PveRestoreError) as caught,
        ):
            self.run_session(cluster)
        self.assertIn("failed: copy failed", str(caught.exception))

    def _killed_task(self) -> FakeCluster:
        """PVE's restore task was killed outright while it copied scsi0: the provider released nothing."""
        cluster = FakeCluster({"status": "stopped", "exitstatus": "unexpected status"})
        cluster.result = {
            "run_id": "task-9",
            "status": "running",
            "disks": {
                "drive-efidisk0": {"status": "released", "nbd_device": "/dev/nbd1"},
                "drive-scsi0": {"status": "serving", "nbd_device": "/dev/nbd0"},
            },
        }
        cluster.log = ["INFO: serving drive-scsi0 from a chain of 3 backups at /dev/nbd0"]
        return cluster

    def test_what_a_killed_task_left_is_released_before_its_vm_is_removed(self):
        cluster = self._killed_task()
        cluster.shell_.leftovers = {
            "devices": {"released": ["/dev/nbd0"], "kept": {}},
            "vm": {"vmid": "120", "lock": "create", "unlocked": True, "kept": None},
        }
        with self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        self.assertEqual(
            str(caught.exception),
            "The restore to VM 120 on node node1 failed: unexpected status. VM 120 the restore had created was removed",
        )
        base = f"restore-9002-{point_ctime(BACKUPS['point-c'])}"
        self.assertEqual(cluster.shell_.cleaned, [base])
        removed = cluster.shell_.removed
        # The run file names the VM to the helper, so it goes afterwards.
        self.assertIn(f"/run/abr/{base}.json", removed[removed.index(f"clean-restore {base}") :])
        self.assertIn("The restore task had left NBD device(s) /dev/nbd0 attached on node node1; released them",
                      self.messages())
        self.assertIn("The restore task had left VM 120 locked (create); unlocked it", self.messages())
        self.assertEqual(cluster.api.started[-1][0], f"DELETE /nodes/{NODE}/qemu/120")

    def test_what_the_helper_cannot_release_is_named_with_the_way_to_release_it(self):
        cluster = self._killed_task()
        cluster.shell_.leftovers = {
            "devices": {"released": [], "kept": {"/dev/nbd0": "nbd-client -d failed with exit code 1"}},
            "vm": {"vmid": "120", "lock": "create", "unlocked": False, "kept": "qm unlock failed with exit code 2"},
        }
        with self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        self.assertIn(
            "failed: unexpected status. NBD device(s) /dev/nbd0 on node node1 are still attached (/dev/nbd0: nbd-client "
            "-d failed with exit code 1); detach them as root on the node with nbd-client -d /dev/nbd0; VM 120 on node "
            "node1 stays locked (create): qm unlock failed with exit code 2",
            str(caught.exception),
        )

    def test_without_the_helper_the_devices_still_serving_are_named(self):
        cluster = self._killed_task()
        cluster.shell_.leftovers = NodeHelperError(
            "The node helper on pve1.example.com refused clean-restore: unknown command clean-restore"
        )
        with self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster)
        self.assertIn(
            "NBD device(s) /dev/nbd0 on node node1 are still attached (the node helper did not release them: The node "
            "helper on pve1.example.com refused clean-restore: unknown command clean-restore); detach them as root on "
            "the node with nbd-client -d /dev/nbd0",
            str(caught.exception),
        )

    def test_a_restore_that_succeeds_leaves_nothing_to_release(self):
        cluster = FakeCluster()
        self.run_session(cluster)
        self.assertEqual(getattr(cluster.shell_, "cleaned", []), [])

    def test_a_stop_stops_the_task_and_removes_the_vm(self):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "interrupted by signal"})
        cluster.stop_during_task = True
        # The stop comes while PVE restores.
        with patch.object(pve_restore, "cancel_requested", lambda task_id: bool(cluster.api.followed)):
            with self.assertRaisesRegex(TaskStopRequested, "VM 120 the restore had created was removed"):
                self.run_session(cluster)
        self.assertTrue(cluster.stopped_by_task)
        self.assertEqual(cluster.shell_.cleaned, [f"restore-9002-{point_ctime(BACKUPS['point-c'])}"])
        self.assertEqual(cluster.api.started[-1][0], f"DELETE /nodes/{NODE}/qemu/120")

    def test_a_stop_before_the_task_starts_leaves_nothing_to_undo(self):
        cluster = FakeCluster()
        with patch.object(pve_restore, "cancel_requested", return_value=True):
            with self.assertRaisesRegex(TaskStopRequested, "^Session stop requested$"):
                self.run_session(cluster)
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.shell_.written, {})

    def test_a_session_the_server_lost_follows_its_task_again(self):
        cluster = FakeCluster()
        ctime = point_ctime(BACKUPS["point-c"])
        cluster.shell_.files[f"/run/abr/restore-9002-{ctime}.result.json"] = json.dumps(cluster.result).encode()
        earlier = {
            "pve_run": {
                "kind": "restore",
                "upid": UPID,
                "node": NODE,
                "target_vmid": "120",
                "created_vm": True,
                "ctime": ctime,
                "run_id": "task-9",
                "storages": {"scsi0": "local-lvm"},
                "log_lines": 40,
            }
        }
        cluster.named["web-restored"] = [{"vmid": "120", "node": NODE}]
        outcome = self.run_session(cluster, result=earlier)
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.api.followed, [{"upid": UPID, "log_start": 40}])
        self.assertEqual(outcome["target_vm_id"], "120")
        self.assertEqual(cluster.name_queries, [])

    def test_an_in_place_restore_turns_the_vm_off_and_restores_over_it(self):
        cluster = FakeCluster()
        cluster.config["scsi0"] = "local-zfs:vm-9002-disk-1,size=5G"
        outcome = self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        self.assertEqual(cluster.api.started[0][0], f"/nodes/{NODE}/qemu/9002/status/stop")
        path, params = cluster.api.started[1]
        self.assertEqual((path, params["vmid"], params["force"]), (f"/nodes/{NODE}/qemu", "9002", 1))
        self.assertNotIn("unique", params)
        config = next(iter(cluster.shell_.written.values()))["guest_config"].splitlines()
        self.assertIn("name: web", config)
        self.assertIn("#qmdump#map:scsi0:drive-scsi0:local-zfs:raw:", config)
        self.assertEqual((outcome["target_vm_id"], outcome["identity_preserved"]), ("9002", True))

    def test_an_in_place_restore_of_a_replicated_vm_names_the_jobs_that_end_before_the_vm_is_off(self):
        cluster = FakeCluster()
        cluster.replication = [
            {"id": "9002-0", "guest": 9002, "type": "local", "target": "node2", "schedule": "yearly"},
            {"id": "9002-1", "guest": "9002", "type": "local", "target": "node3", "disable": 1},
            {"id": "900-0", "guest": 900, "type": "local", "target": "node4"},
        ]

        outcome = self.run_session(cluster, {"restore_mode": "in_place", "force": True})

        [warning] = [update["warning"] for update in self.progress if update.get("warning")]
        self.assertEqual((warning["code"], warning["vm_name"]), ("pve_replication_ends", "web"))
        self.assertIn("replication job 9002-0 to node node2, 9002-1 to node node3. ", warning["message"])
        self.assertNotIn("900-0", warning["message"])
        self.assertEqual(outcome["warnings"], [warning["message"]])
        said = [str(update.get("message")) for update in self.progress]
        self.assertLess(said.index(warning["message"]), next(i for i, text in enumerate(said) if text.startswith("Turning off web")))

    def test_an_in_place_restore_without_replication_or_an_answer_about_it_says_nothing(self):
        for replication in ([], None, [{"id": "900-0", "guest": 900, "target": "node2"}], PveApiError("GET /cluster/replication: 596 timeout")):
            with self.subTest(replication=str(replication)):
                cluster = FakeCluster()
                cluster.replication = replication
                self.assertEqual(self.run_session(cluster, {"restore_mode": "in_place", "force": True})["warnings"], [])

    def test_a_restore_as_a_new_vm_does_not_ask_for_replication(self):
        cluster = FakeCluster()
        cluster.replication = [{"id": "9002-0", "guest": 9002, "target": "node2"}]

        self.assertEqual(self.run_session(cluster)["warnings"], [])

    def test_an_in_place_restore_leaves_a_physical_disk_as_it_is(self):
        self.add_physical_disk()
        cluster = FakeCluster()
        cluster.config["scsi10"] = "/dev/disk/by-id/ata-disk-1,size=5G"
        outcome = self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        run = next(iter(cluster.shell_.written.values()))
        self.assertNotIn("drive-scsi10", run["disks"])
        config = run["guest_config"].splitlines()
        self.assertNotIn("#qmdump#map:scsi10:drive-scsi10::raw:", config)
        self.assertIn("scsi10: /dev/disk/by-id/ata-disk-1,size=5G", config)
        self.assertIn(
            "scsi10 is a physical disk (/dev/disk/by-id/ata-disk-1); an in-place restore leaves it as it is, without "
            "the backup's data of it",
            outcome["warnings"],
        )
        self.assertEqual(outcome["disk_count"], 3)

    def test_a_new_vm_gets_a_physical_disk_as_a_volume(self):
        self.add_physical_disk()
        cluster = FakeCluster()
        outcome = self.run_session(cluster)
        run = next(iter(cluster.shell_.written.values()))
        self.assertEqual(run["disks"]["drive-scsi10"]["chain"], ["task-a/scsi10", "task-b/scsi10", "task-c/scsi10"])
        self.assertIn("#qmdump#map:scsi10:drive-scsi10:local-lvm:raw:", run["guest_config"].splitlines())
        self.assertIn(
            "scsi10 was a physical disk (/dev/disk/by-id/ata-disk-1); the new VM gets it as a volume on local-lvm",
            outcome["warnings"],
        )

    def test_the_session_records_that_it_starts_a_restore_before_it_starts_it(self):
        self.run_session(cluster := FakeCluster())
        runs = self.runs()
        self.assertEqual((runs[0]["state"], runs[0]["target_vmid"], runs[0]["created_vm"]), ("starting", "120", True))
        self.assertNotIn("upid", runs[0])
        self.assertEqual(runs[1]["upid"], UPID)
        self.assertEqual(len(cluster.api.started), 1)

    def starting(self, **changes) -> dict:
        return {
            "pve_run": {
                "kind": "restore",
                "state": "starting",
                "node": NODE,
                "target_vmid": "120",
                "created_vm": True,
                "ctime": point_ctime(BACKUPS["point-c"]),
                "run_id": "task-9",
                "storages": {"scsi0": "local-lvm"},
                "prepared_at": 1795000000.0,
                **changes,
            }
        }

    def test_a_restore_the_server_lost_while_starting_it_is_found_by_its_run_and_followed(self):
        cluster = FakeCluster()
        ctime = point_ctime(BACKUPS["point-c"])
        cluster.shell_.files[f"/run/abr/restore-9002-{ctime}.result.json"] = json.dumps(cluster.result).encode()
        other = "UPID:node1:0004B3A9:01C9F3E9:691F0A30:qmrestore:120:root@pam:"
        cluster.pve_tasks = [
            {"upid": other, "user": "root@pam", "starttime": 1795000001},
            {"upid": UPID, "user": "abr@pve!altastor-inv1", "starttime": 1795000002},
        ]
        cluster.task_logs[UPID] = ["INFO: run task-9: restore of backup/9002/qemu-1 to VM 120 from s3://backups/pve"]
        outcome = self.run_session(cluster, result=self.starting())
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.api.followed, [{"upid": UPID, "log_start": 0}])
        self.assertEqual(
            cluster.task_queries,
            [{"vmid": "120", "typefilter": "qmrestore", "since": 1794999400, "source": "all", "limit": 100}],
        )
        self.assertEqual(outcome["target_vm_id"], "120")
        self.assertTrue(any("which this session started before the server stopped" in m for m in self.messages()))

    def test_a_restore_that_never_started_starts_again(self):
        cluster = FakeCluster()
        outcome = self.run_session(cluster, result=self.starting())
        self.assertEqual(cluster.api.started[0][0], f"/nodes/{NODE}/qemu")
        self.assertEqual(outcome["target_vm_id"], "120")
        self.assertTrue(any("never started" in m for m in self.messages()))

    def test_a_node_whose_nbd_devices_are_all_in_use_is_refused_before_the_start(self):
        for devices, message in (
            ("16\n16\n", "All 16 kernel NBD devices of node node1 are in use"),
            ("0\n0\n", "The nbd kernel module is not loaded on node node1"),
        ):
            with self.subTest(message=message):
                cluster = FakeCluster()
                cluster.shell_.nbd = devices
                with self.assertRaisesRegex(PveRestoreError, message):
                    self.run_session(cluster)
                self.assertEqual(cluster.api.started, [])

    def failed_in_place(self, **refused):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "command failed"})
        cluster.state = "stopped"
        cluster.config.update(agent="1", description="the web server", smbios1="uuid=1234", boot="order=scsi0;net0")
        cluster.config_after_start = {"memory": "128", "meta": "rtime=1"}
        cluster.refused = refused
        with self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        return cluster, str(caught.exception)

    def test_a_failed_in_place_restore_puts_the_configuration_back_without_the_disks(self):
        cluster, message = self.failed_in_place()

        kept = {key: value for key, value in CONFIG.items() if key not in ("scsi0", "efidisk0", "tpmstate0")}
        for key, value in {**kept, "agent": "1", "description": "the web server", "smbios1": "uuid=1234"}.items():
            self.assertEqual(cluster.config.get(key), value, key)
        for key in ("scsi0", "efidisk0", "tpmstate0", "boot"):
            self.assertNotIn(key, cluster.config)
        self.assertEqual(len(cluster.api.started), 1)
        self.assertIn("PVE had removed the drives of web (9002) and replaced its configuration", message)
        self.assertIn("its name, options, network, CPU, memory and hardware settings were put back, not its drives and boot order; restore it again", message)
        self.assertNotIn("set by hand", message)

    def test_what_the_token_may_not_set_is_named_with_its_values(self):
        cluster, message = self.failed_in_place(**{"VM.Config.CPU": {"cores", "sockets"}, "VM.Config.Memory": {"memory"}})

        self.assertEqual((cluster.config.get("name"), cluster.config.get("memory")), ("web", "128"))
        self.assertIn("its name, options, network and hardware settings were put back, not its drives", message)
        self.assertIn('cores="2" (Permission check failed (VM.Config.CPU))', message)
        self.assertIn('memory="2048" (Permission check failed (VM.Config.Memory))', message)
        self.assertIn("abr inventory edit --password gives it", message)

    def test_without_any_setting_put_back_the_vm_is_named_by_its_vmid(self):
        everything = {"name", "bios", "ostype", "agent", "description", "net0", "net1", "cores", "sockets", "memory", "smbios1"}
        _cluster, message = self.failed_in_place(**{"VM.Config.Options": everything})

        self.assertIn("VM 9002, formerly web,", message)
        self.assertIn("none of its settings could be put back", message)
        self.assertIn('name="web"', message)

    def test_a_refused_tag_does_not_cost_the_name(self):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "command failed"})
        cluster.state = "stopped"
        cluster.config.update(tags="prod;web")
        cluster.config_after_start = {"memory": "128"}
        cluster.refused = {"Sys.Modify": {"tags"}}
        with self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        message = str(caught.exception)

        self.assertEqual(cluster.config.get("name"), "web")
        self.assertIn("web (9002)", message)
        self.assertIn('tags="prod;web" (Permission check failed (Sys.Modify))', message)

    def test_one_refused_key_does_not_cost_the_rest_of_its_group(self):
        cluster, message = self.failed_in_place(**{"VM.Config.HWType": {"smbios1"}})

        self.assertEqual(cluster.config.get("bios"), "ovmf")
        self.assertIn('smbios1="uuid=1234"', message)

    def test_a_locked_shell_is_named_with_the_unlock_command(self):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "command failed"})
        cluster.state = "stopped"
        cluster.config_after_start = {"memory": "128", "lock": "create"}
        with self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})

        self.assertIn("left it locked (create): run qm unlock 9002 on the node, then restore it again", str(caught.exception))
        self.assertEqual(cluster.puts, [])

    def test_a_second_failure_over_the_shell_puts_back_what_the_first_one_saved(self):
        saved = {"name": "web", "cores": 2, "memory": "2048", "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0,firewall=1"}
        earlier = {
            "id": "first", "task_type": "restore", "hypervisor_id": "inv-1", "created_at": "2026-12-04T10:00:00+00:00",
            "result": {"pve_run": {"target_vmid": "9002", "original_config": saved}},
        }
        cluster = FakeCluster({"status": "stopped", "exitstatus": "command failed"})
        cluster.state = "stopped"
        cluster.config = {"memory": "128", "meta": "rtime=1"}
        with patch.dict(TASKS, {"first": earlier}), self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})

        self.assertEqual((cluster.config.get("name"), cluster.config.get("cores"), cluster.config.get("memory")), ("web", 2, "2048"))
        self.assertIn("its name, network, CPU and memory settings were put back", str(caught.exception))

    def test_a_vm_without_a_name_that_is_not_the_shell_is_still_refused(self):
        cluster = FakeCluster()
        cluster.config = {"memory": "4096", "cores": 4, "net0": "virtio=BC:24:11:99:99:99,bridge=vmbr0", "smbios1": "uuid=0f0f0f0f-0000-4000-8000-000000000000"}
        cluster.located = {**cluster.located, "name": "VM 9002"}
        with self.assertRaisesRegex(PveRestoreError, "is now named"):
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        self.assertEqual(cluster.api.started, [])

    def test_a_locked_shell_is_refused_with_the_lock_and_not_with_its_name(self):
        path = Path(BACKUPS["point-c"]["artifact"]["manifest_path"])
        manifest = json.loads(path.read_text())
        smbios = "uuid=0f0f0f0f-0000-4000-8000-000000000000"
        manifest["vm_config"]["guest_config"] = f"smbios1: {smbios}\n" + GUEST_CONFIG
        path.write_text(json.dumps(manifest))
        for config in ({"memory": "128", "meta": "rtime=1"}, {"memory": "128", "cores": 2, "smbios1": smbios}):
            with self.subTest(config=config):
                cluster = FakeCluster()
                cluster.config = {**config, "lock": "create"}
                cluster.located = {**cluster.located, "name": "VM 9002"}
                with self.assertRaises(PveRestoreError) as caught:
                    self.run_session(cluster, {"restore_mode": "in_place", "force": True})
                self.assertIn("web (9002) is locked (create) by PVE and has no name and no disks", str(caught.exception))
                self.assertIn(
                    "When no PVE task of VM 9002 runs, run qm unlock 9002 on the node, then restore it again", str(caught.exception)
                )
                self.assertEqual(cluster.api.started, [])

    def test_a_locked_vm_keeps_its_own_reason(self):
        for changed, reason in (({"lock": "backup"}, r"^web \(9002\) is locked \(backup\) by PVE$"), ({"lock": "backup", "name": "db"}, "is now named db")):
            with self.subTest(changed=changed):
                cluster = FakeCluster()
                cluster.config = {**cluster.config, **changed}
                with self.assertRaisesRegex(PveRestoreError, reason):
                    self.run_session(cluster, {"restore_mode": "in_place", "force": True})
                self.assertEqual(cluster.api.started, [])

    def test_a_failed_in_place_restore_that_kept_the_vm_says_so(self):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "command failed"})
        cluster.state = "stopped"
        with self.assertRaisesRegex(PveRestoreError, "web \\(9002\\) keeps its 3 disk\\(s\\) and its configuration"):
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        self.assertEqual(cluster.puts, [])

    def test_the_configuration_is_saved_in_the_run_so_a_restart_can_put_it_back(self):
        _cluster, _message = self.failed_in_place()

        runs = [update["pve_run"] for update in self.progress if isinstance(update.get("pve_run"), dict)]
        self.assertTrue(runs)
        self.assertTrue(all(run.get("original_config", {}).get("name") == "web" for run in runs))
        self.assertNotIn("scsi0", runs[-1]["original_config"])

    def test_a_restore_over_the_empty_shell_a_failed_one_left_goes_ahead(self):
        cluster = FakeCluster({"status": "stopped", "exitstatus": "OK"})
        cluster.state = "stopped"
        cluster.config = {"memory": "128", "meta": "rtime=1"}
        try:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        except PveRestoreError as exc:
            self.assertNotIn("now named", str(exc))
        self.assertEqual(len(cluster.api.started), 1)
        self.assertTrue(any("has no name and no disks, as a failed in-place restore leaves it" in str(update.get("message")) for update in self.progress))

    def with_backup_uid(self, uid: str | None) -> None:
        path = Path(BACKUPS["point-c"]["artifact"]["manifest_path"])
        manifest = json.loads(path.read_text())
        meta = f"meta: creation-qemu=11.1.3,ctime=1796588230,uid={uid}\n" if uid else ""
        manifest["vm_config"]["guest_config"] = meta + GUEST_CONFIG
        path.write_text(json.dumps(manifest))

    def test_an_in_place_restore_over_another_guest_on_the_vmid_is_refused_before_the_vm_is_stopped(self):
        self.with_backup_uid(BACKUP_UID)
        cluster = FakeCluster()
        cluster.config["meta"] = f"creation-qemu=11.1.3,ctime=1796588310,rtime=1796588310149,uid={OTHER_UID}"

        with self.assertRaises(PveRestoreError) as caught:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})

        message = str(caught.exception)
        self.assertIn("In-place recovery replaces VM 9002, which now holds another VM", message)
        self.assertIn(f"uid {OTHER_UID}, while the backed-up web had uid {BACKUP_UID}", message)
        self.assertIn("so PVE would not restore over it. VM 9002 is left as it is; restore the backup as a new VM", message)
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.state, "running")
        self.assertEqual(cluster.puts, [])

    def test_another_guest_with_another_name_is_named_as_another_guest(self):
        self.with_backup_uid(BACKUP_UID)
        cluster = FakeCluster()
        cluster.config.update(name="db", meta=f"uid={OTHER_UID}")

        with self.assertRaisesRegex(PveRestoreError, "which now holds another VM"):
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        self.assertEqual(cluster.api.started, [])

    def test_the_same_guest_or_a_side_without_a_uid_is_restored_over(self):
        for backup_uid, current_meta in (
            (BACKUP_UID, f"creation-qemu=11.1.3,ctime=1796588230,rtime=1796588230411,uid={BACKUP_UID}"),
            (BACKUP_UID, f"uid={BACKUP_UID}"),
            (BACKUP_UID, "creation-qemu=9.0.2,ctime=1733"),
            (None, f"uid={OTHER_UID}"),
        ):
            with self.subTest(backup_uid=backup_uid, current_meta=current_meta):
                self.with_backup_uid(backup_uid)
                cluster = FakeCluster()
                cluster.config["meta"] = current_meta

                self.run_session(cluster, {"restore_mode": "in_place", "force": True})

                self.assertTrue(any(path.endswith("/qemu") for path, _params in cluster.api.started))

    def test_a_restore_to_a_new_vm_does_not_look_at_identities(self):
        self.with_backup_uid(BACKUP_UID)
        cluster = FakeCluster()
        cluster.config["meta"] = f"uid={OTHER_UID}"

        self.run_session(cluster)

        self.assertTrue(any(path.endswith("/qemu") for path, _params in cluster.api.started))

    def test_an_in_place_restore_over_a_vm_with_another_name_is_refused(self):
        cluster = FakeCluster()
        cluster.config["name"] = "db"
        with self.assertRaisesRegex(PveRestoreError, "now named db, not web"):
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})
        self.assertEqual(cluster.api.started, [])

    def test_an_in_place_restore_onto_a_bridge_the_node_lacks_is_refused_before_the_vm_is_turned_off(self):
        cluster = FakeCluster()
        cluster.node_bridges = ["vmbr0", "vmbr5"]

        with self.assertRaises(PveRestoreError) as raised:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True, "power_on": True})

        self.assertEqual(
            str(raised.exception),
            f"Network adapter net1 would land on bridge vmbr1, which node {NODE} does not have; add the bridge to the "
            "node, or restore the VM as a new VM and map the adapter to one of vmbr0, vmbr5",
        )
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.puts, [])
        self.assertEqual(cluster.state, "running")

    def test_an_in_place_restore_onto_a_bridge_abr_may_not_use_names_the_missing_right(self):
        cluster = FakeCluster()
        cluster.node_bridges = ["vmbr0"]
        cluster.hidden_bridges = {"vmbr1": "abr@pve"}

        with self.assertRaises(PveRestoreError) as raised:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True, "power_on": True})

        self.assertEqual(
            str(raised.exception),
            "Network adapter net1 would land on bridge vmbr1, which AltaStor may not use: its Proxmox VE user abr@pve "
            f"has no SDN.Use on /sdn/zones/localnetwork/vmbr1, so node {NODE} does not list the bridge to it either. "
            "Give abr@pve SDN.Use on /sdn/zones/localnetwork/vmbr1 in Proxmox VE, or restore the VM as a new VM and "
            "map the adapter to one of vmbr0",
        )
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.state, "running")

    def test_a_new_vm_on_a_bridge_abr_may_not_use_is_refused_naming_the_right_and_creates_nothing(self):
        cluster = FakeCluster()
        cluster.node_bridges = ["vmbr0"]
        cluster.hidden_bridges = {"vmbr1": "abr@pve"}

        with self.assertRaises(PveRestoreError) as raised:
            self.run_session(cluster)

        message = str(raised.exception)
        self.assertIn("which AltaStor may not use: its Proxmox VE user abr@pve has no SDN.Use", message)
        self.assertTrue(message.endswith("or map it to one of vmbr0"), message)
        self.assertNotIn("does not have", message)
        self.assertEqual(cluster.api.started, [])

    def test_the_node_checks_the_repository_without_the_encryption_key(self):
        cluster = FakeCluster()
        self.run_session(cluster, {"encryption_key": "secret-key"})
        repository, secrets = cluster.shell_.checked[0]
        # The run file adds how nbdkit reads the chains, which the check does not need.
        written = next(iter(cluster.shell_.written.values()))["repository"]
        written["s3"] = {
            key: value for key, value in written["s3"].items() if key not in ("read_threads", "read_ahead")
        }
        self.assertEqual(repository, written)
        self.assertEqual(secrets, {"secret_key": "s3-secret"})
        self.assertIn(f"Node {NODE} reaches repository S3", self.messages())

    def test_an_in_place_restore_from_a_repository_the_node_cannot_reach_is_refused_before_the_vm_is_turned_off(self):
        cluster = FakeCluster()
        cluster.shell_.unreachable = "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000"

        with self.assertRaises(PveRestoreError) as raised:
            self.run_session(cluster, {"restore_mode": "in_place", "force": True})

        self.assertEqual(
            str(raised.exception),
            f"Node {NODE} cannot reach repository S3: S3 bucket 'backups' is not accessible at endpoint "
            "http://s3.example.com:9000",
        )
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.puts, [])
        self.assertEqual(cluster.state, "running")
        self.assertEqual((cluster.shell_.written, cluster.shell_.offered), ({}, {}))

    def test_a_restore_from_a_repository_whose_key_the_storage_refuses_names_the_key_and_creates_no_vm(self):
        cluster = FakeCluster()
        cluster.shell_.unreachable = (
            "S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: No response body.. Create the "
            "bucket or enable bucket auto-creation."
        )
        self.bucket_reply = S3Reply(403, "InvalidAccessKeyId", "The Access Key Id you provided does not exist", "")

        with self.assertLogs("python.srv.plugins.pve.pve_backup", "WARNING"), self.assertRaises(PveRestoreError) as raised:
            self.run_session(cluster)

        self.assertRegex(
            str(raised.exception),
            rf"^Node {NODE} cannot use repository S3: The S3 server at \S+ does not know the access key '[^']+'\. Check "
            r"the access key\. If the key was changed on the S3 server, give the repository the current one: abr repo "
            r'edit --name "S3" --access-key <key> --secret-key$',
        )
        self.assertEqual(cluster.api.started, [])
        self.assertEqual((cluster.shell_.written, cluster.shell_.offered), ({}, {}))

    def test_a_manifest_the_server_cannot_read_with_a_refused_key_names_the_key(self):
        from python.srv.services import session_manifests

        unreadable = session_manifests.ManifestUnreadable(
            "the manifest in pve/web/task-c cannot be read: S3 bucket 'backups' is not accessible at endpoint "
            "http://s3.example.com:9000: No response body.. Create the bucket or enable bucket auto-creation."
        )
        self.bucket_reply = S3Reply(403, "InvalidAccessKeyId", "Your account is disabled; please contact your administrator.", "")
        cluster = FakeCluster()

        with (
            patch.object(session_manifests, "restore_manifest", side_effect=unreadable),
            self.assertLogs("python.srv.plugins.pve.pve_restore", "WARNING"),
            self.assertRaises(PveRestoreError) as raised,
        ):
            self.run_session(cluster)

        self.assertEqual(
            str(raised.exception),
            "The manifest of restore point point-c cannot be read from repository S3: The S3 server at "
            "http://s3.example.com:9000 does not know the access key 'abr-dev'. Check the access key. If the key was "
            'changed on the S3 server, give the repository the current one: abr repo edit --name "S3" --access-key '
            "<key> --secret-key",
        )
        self.assertEqual(cluster.api.started, [])

    def test_a_manifest_the_server_cannot_read_for_another_reason_keeps_the_reason_without_the_create_bucket_advice(self):
        from python.srv.services import session_manifests

        not_answering = (
            "the manifest in pve/web/task-c cannot be read: S3 bucket 'backups' is not accessible at endpoint "
            "http://s3.example.com:9000: curlCode: 7, Couldn't connect to server. Create the bucket or enable "
            "bucket auto-creation."
        )
        served = (
            "the manifest in pve/web/task-c cannot be read: S3 bucket 'backups' is not accessible at endpoint "
            "http://s3.example.com:9000: No response body."
        )
        for text, reply, shown in (
            (
                not_answering,
                None,
                (
                    "The manifest of restore point point-c cannot be read: the manifest in pve/web/task-c cannot be "
                    "read: S3 bucket 'backups' is not accessible at endpoint http://s3.example.com:9000: curlCode: 7, "
                    "Couldn't connect to server."
                ),
            ),
            (served, S3Reply(200, "", "", "us-east-1"), f"The manifest of restore point point-c cannot be read: {served}"),
        ):
            with self.subTest(shown=shown[-40:]):
                self.bucket_reply = reply
                with (
                    patch.object(session_manifests, "restore_manifest", side_effect=session_manifests.ManifestUnreadable(text)),
                    self.assertRaises(PveRestoreError) as raised,
                ):
                    self.run_session(FakeCluster())
                self.assertEqual(str(raised.exception), shown)

    def test_a_restore_to_a_new_vm_from_a_repository_the_node_cannot_reach_creates_no_vm(self):
        cluster = FakeCluster()
        cluster.shell_.unreachable = "mounting //nas/backup failed: mount error(13): Permission denied"

        with self.assertRaisesRegex(PveRestoreError, f"^Node {NODE} cannot reach repository S3: mounting //nas/backup"):
            self.run_session(cluster)

        self.assertEqual(cluster.api.started, [])
        self.assertEqual((cluster.shell_.written, cluster.shell_.offered), ({}, {}))

    def test_a_host_account_the_file_server_refuses_is_named_by_reading_the_chain_folder(self):
        cluster = FakeCluster()
        cluster.shell_.unreachable = "mounting //nas/backup failed: mount error(13): Permission denied"
        cause = (
            "the file server refuses the host account abr-hosts (NT_STATUS_LOGON_FAILURE): give the repository the "
            "account's current password with abr repo edit --host-password"
        )

        with (
            patch.object(session_lock, "host_access_problem", return_value=cause) as diagnosed,
            self.assertRaises(PveRestoreError) as raised,
        ):
            self.run_session(cluster)

        self.assertTrue(str(raised.exception).startswith(f"Node {NODE} cannot reach repository S3: mounting //nas/backup"))
        self.assertTrue(str(raised.exception).endswith(f"Permission denied. The cause: {cause}"), str(raised.exception))
        (repository, folder), options = diagnosed.call_args
        self.assertEqual(options, {"writes": False})
        self.assertIsInstance(folder, Path)
        self.assertEqual(cluster.api.started, [])

    def test_a_new_vm_under_a_name_a_vm_of_the_cluster_has_is_refused_before_anything_is_made(self):
        cluster = FakeCluster()
        cluster.named["Web-Restored"] = [{"vmid": "104", "node": NODE}, {"vmid": "131", "node": "node2"}]

        with self.assertRaisesRegex(
            PveRestoreError,
            r"^A VM named web-restored already exists in Proxmox VE \(VM 104 on node node1, VM 131 on node node2\); "
            r"it is left as it is and no VM is created\. Restore under another name$",
        ):
            self.run_session(cluster)

        self.assertEqual(cluster.name_queries, ["web-restored"])
        self.assertEqual(cluster.api.started, [])
        self.assertEqual(cluster.next_ids, ["120", "121", "122"])
        self.assertEqual((cluster.shell_.written, cluster.shell_.offered), ({}, {}))
        self.assertEqual(self.runs(), [])

    def test_a_new_vm_under_a_free_name_asks_the_cluster_once_and_is_restored(self):
        cluster = FakeCluster()
        cluster.named["web"] = [{"vmid": "9002", "node": NODE}]

        self.run_session(cluster)

        self.assertEqual(cluster.name_queries, ["web-restored"])
        self.assertEqual(len(cluster.api.started), 1)

    def test_an_in_place_restore_does_not_ask_for_its_own_name(self):
        cluster = FakeCluster()
        cluster.named["web"] = [{"vmid": "9002", "node": NODE}]

        self.run_session(cluster, {"restore_mode": "in_place", "force": True})

        self.assertEqual(cluster.name_queries, [])

    def test_an_in_place_restore_ignores_a_mapping_and_checks_the_bridges_the_vm_was_backed_up_with(self):
        cluster = FakeCluster()
        cluster.node_bridges = ["vmbr0", "vmbr9"]

        with self.assertRaisesRegex(PveRestoreError, "land on bridge vmbr1, which node"):
            self.run_session(cluster, {"restore_mode": "in_place", "force": True, "network_map": {"vmbr1": "vmbr9"}})

        self.assertEqual(cluster.api.started, [])

    def test_what_pve_cannot_take_is_refused_before_anything_changes(self):
        for parameters, cluster_change, message in (
            ({"target_vm_name": "web restored"}, None, "cannot name a Proxmox VE VM"),
            ({"target_host_name": "node2"}, None, "Node node2 is offline"),
            ({"target_datastore_name": "nope"}, None, "Storage nope for disk efidisk0 does not hold VM disks"),
            ({"network_map": {"vmbr1": "vmbr9"}}, None, "bridge vmbr9, which node node1 does not have"),
            (
                {},
                lambda cluster: cluster.storages["local-lvm"].update(active=0),
                "local-lvm for disk efidisk0 is not active",
            ),
        ):
            with self.subTest(message=message):
                cluster = FakeCluster()
                if cluster_change:
                    cluster_change(cluster)
                with self.assertRaisesRegex(PveRestoreError, message):
                    self.run_session(cluster, parameters)
                self.assertEqual(cluster.api.started, [])


class InterruptedRestoreTests(unittest.TestCase):
    def test_a_restore_following_its_pve_task_runs_again_and_one_before_it_fails(self):
        records = {
            "starting": {
                "id": "starting",
                "status": "running",
                "task_type": "restore",
                "result": {"pve_run": {"state": "starting", "node": NODE}},
            },
            "following": {
                "id": "following",
                "status": "running",
                "task_type": "restore",
                "result": {"pve_run": {"upid": UPID, "node": NODE}},
            },
            "before-start": {"id": "before-start", "status": "running", "task_type": "restore", "result": {}},
        }
        persisted: dict[str, dict] = {}

        def persist(record):
            persisted[record["id"]] = record
            records[record["id"]] = record

        with patch.object(backup_catalog, "catalog_records", lambda collection: list(records.values())), patch.object(
            backup_catalog, "persist_task", persist
        ), patch.object(backup_catalog, "_start_interrupted_task_sweep", lambda tasks: None):
            with self.assertLogs("python.srv.services.backup_catalog", "WARNING"):
                backup_catalog.fail_interrupted_tasks()
        self.assertEqual((persisted["following"]["status"], persisted["before-start"]["status"]), ("queued", "failed"))
        self.assertIn("restore task", persisted["following"]["logs"][-1]["message"])
        self.assertIn("finishes the restore", persisted["following"]["logs"][-1]["message"])
        self.assertEqual(persisted["starting"]["status"], "queued")
        self.assertIn("looks for that task", persisted["starting"]["logs"][-1]["message"])


class RestoreContextTests(unittest.TestCase):
    def test_a_pve_volume_is_a_datastore_and_a_windows_drive_is_not_one(self):
        self.assertEqual(
            vm_platforms._parse_datastore_path_parts("local-lvm:vm-9002-disk-1"), ("local-lvm", None, "vm-9002-disk-1")
        )
        self.assertEqual(
            vm_platforms._parse_datastore_path_parts("local-dir:9002/vm-9002-disk-0.qcow2"),
            ("local-dir", None, "9002/vm-9002-disk-0.qcow2"),
        )
        self.assertEqual(vm_platforms._parse_datastore_path_parts("C:\\VMs\\a.vhdx"), ("C:", "VMs", "a.vhdx"))

    def test_the_source_vm_of_a_pve_point_has_its_node_storage_firmware_and_adapters(self):
        RESOURCES_BY_HV.clear()
        self.addCleanup(RESOURCES_BY_HV.clear)
        manifest = _manifest("task-c", CHAIN[2][2])
        source = restore_targets._build_restore_source_vm({"id": "point-c", "inventory_id": "inv-1", "vm_id": "9002"}, manifest)
        self.assertEqual(
            (source["original_host"], source["original_datastore"], source["firmware"]), (NODE, "local-lvm", "efi")
        )
        self.assertEqual((source["cpu_count"], source["memory_mb"]), (2, 2048))
        self.assertEqual(
            [(nic["label"], nic["source_network"], nic["mac_address"]) for nic in source["nics"]],
            [("net0", "vmbr0", "BC:24:11:00:00:01"), ("net1", "vmbr1", "BC:24:11:00:00:02")],
        )


class _RoomCluster:
    def __init__(self, room):
        self.room = room
        self.asked = []

    def room_for(self, node, vm_id=None):
        self.asked.append((node, vm_id))
        if isinstance(self.room, Exception):
            raise self.room
        return self.room, {}


class RoomBeforeTheVmIsTouchedTests(unittest.TestCase):
    GIB = 1 << 30

    def disks(self, **sizes):
        return {drive: {"capacity_bytes": gib * self.GIB, "data_bytes": self.GIB} for drive, gib in sizes.items()}

    def test_a_storage_filled_since_the_restore_started_stops_it_before_any_vm_changes(self):
        cluster = _RoomCluster({"local-lvm": {"free": self.GIB // 2, "type": "lvm", "own": 3 * self.GIB}})

        with self.assertRaises(PveRestoreError) as raised:
            pve_restore._check_room(
                cluster, "n1", {"scsi0": "local-lvm", "scsi1": "local-lvm"}, self.disks(scsi0=3, scsi1=1), "103"
            )

        self.assertEqual(
            str(raised.exception),
            "Datastore 'local-lvm' on node n1 does not have enough free space for the disks that land on it: 4.00 GiB "
            "required, 0.50 GiB free and 3.00 GiB that Proxmox VE frees when it removes the VM's own volumes there "
            "before it writes the restored ones. The restore stopped before it changed any VM",
        )
        self.assertEqual(cluster.asked, [("n1", "103")])

    def test_disks_that_fit_once_the_vms_own_volumes_are_gone_go_on(self):
        cluster = _RoomCluster({"local-lvm": {"free": self.GIB // 2, "type": "lvm", "own": 3 * self.GIB}})

        pve_restore._check_room(cluster, "n1", {"scsi0": "local-lvm"}, self.disks(scsi0=3), "103")

    def test_a_new_vm_frees_nothing(self):
        cluster = _RoomCluster({"local-lvm": {"free": 2 * self.GIB, "type": "lvm", "own": 3 * self.GIB}})

        with self.assertRaises(PveRestoreError):
            pve_restore._check_room(cluster, "n1", {"scsi0": "local-lvm"}, self.disks(scsi0=3), None)
        self.assertEqual(cluster.asked, [("n1", None)])

    def test_a_disk_moved_since_the_backup_is_counted_where_it_is_now(self):
        cluster = _RoomCluster(
            {"local-lvm": {"free": 10 * self.GIB, "type": "lvm"}, "zfs": {"free": self.GIB, "type": "lvm", "own": 0}}
        )

        with self.assertRaises(PveRestoreError) as raised:
            pve_restore._check_room(cluster, "n1", {"scsi0": "local-lvm", "scsi1": "zfs"}, self.disks(scsi0=3, scsi1=2), "103")

        self.assertIn("Datastore 'zfs' on node n1", str(raised.exception))

    def test_a_drive_left_out_of_the_restore_takes_no_room(self):
        cluster = _RoomCluster({"local-lvm": {"free": self.GIB, "type": "lvm"}})

        pve_restore._check_room(cluster, "n1", {"scsi0": "local-lvm"}, self.disks(scsi0=1, scsi1=500), "103")

    def test_a_restore_started_before_the_check_existed_is_not_asked_about(self):
        cluster = _RoomCluster({})

        pve_restore._check_room(cluster, "n1", {"scsi0": "local-lvm"}, {}, "103")

        self.assertEqual(cluster.asked, [])

    def test_a_storage_the_node_does_not_report_now_is_left_to_the_storage_check(self):
        cluster = _RoomCluster({"other": {"free": 0, "type": "lvm"}})

        pve_restore._check_room(cluster, "n1", {"scsi0": "local-lvm"}, self.disks(scsi0=4), "103")

        self.assertEqual(cluster.asked, [("n1", "103")])

    def test_a_thin_storage_is_not_judged_by_the_room_it_shows(self):
        cluster = _RoomCluster({"local-lvm": {"free": 0, "type": "lvmthin", "own": 0}})

        pve_restore._check_room(cluster, "n1", {"scsi0": "local-lvm"}, self.disks(scsi0=4), "103")

    def test_a_node_that_cannot_tell_its_room_now_lets_the_restore_go_on_as_before(self):
        for error in (PveApiError("GET /nodes/n1/storage: timed out"), PveError("no answer"), OSError("reset"), KeyError("total")):
            with self.subTest(error=type(error).__name__):
                cluster = _RoomCluster(error)

                with self.assertLogs(pve_restore.logger, "WARNING") as logged:
                    pve_restore._check_room(cluster, "n1", {"scsi0": "local-lvm"}, self.disks(scsi0=4), "103")

                self.assertIn("could not be read again before the restore", logged.output[0])


if __name__ == "__main__":
    unittest.main()
