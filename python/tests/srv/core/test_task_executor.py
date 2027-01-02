# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import pathlib
import shutil
import sys
import tempfile
import types
import json
from datetime import datetime, timezone
import subprocess
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from typing import Callable, ClassVar

try:
    from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, RESOURCES_BY_HV, TASKS
    from python.srv.core.storage_tool import StorageToolError
    from python.srv.core.subprocess_util import DataPathStalled, ProcessCancelled
    from python.srv.core.task_executor import TaskStopRequested, run_task
    from python.srv.plugins.vcenter.vcenter_disk_types import VddkDiskType
    # Loads the server's modules before a test puts a fake vCenter module in their place, also those run_task loads
    from python.srv.services import backup_catalog  # noqa: F401
    from python.srv.services.engine import replica_update  # noqa: F401
    from python.srv.plugins.vcenter.vcenter_backup import (
        _accumulate_tool_sizes,
        _compression_ratio,
        _parse_tool_result,
    )
except ModuleNotFoundError:
    repo_root = pathlib.Path(__file__).resolve().parents[4]
    venv_lib = repo_root / ".venv" / "lib"
    for site_packages in sorted(venv_lib.glob("python*/site-packages")):
        sys.path.insert(0, str(site_packages))
    from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, RESOURCES_BY_HV, TASKS
    from python.srv.core.storage_tool import StorageToolError
    from python.srv.core.subprocess_util import DataPathStalled, ProcessCancelled
    from python.srv.core.task_executor import TaskStopRequested, run_task
    from python.srv.plugins.vcenter.vcenter_disk_types import VddkDiskType
    # Loads the server's modules before a test puts a fake vCenter module in their place, also those run_task loads
    from python.srv.services import backup_catalog  # noqa: F401
    from python.srv.services.engine import replica_update  # noqa: F401
    from python.srv.plugins.vcenter.vcenter_backup import (
        _accumulate_tool_sizes,
        _compression_ratio,
        _parse_tool_result,
    )

from python.tests.srv.s3_keys import S3_KEYS

# Progress the mover prints before its --json result document.
TOOL_PROGRESS = "2%\n50%\n100%\n"
ONE_DISK_AT_A_TIME = {"ALTASTOR_VSPHERE_PARALLEL_DISKS": "1", "ALTASTOR_VSPHERE_DISKS_PER_SERVER": "1"}
TWO_DISKS_AT_A_TIME = {"ALTASTOR_VSPHERE_PARALLEL_DISKS": "2", "ALTASTOR_VSPHERE_DISKS_PER_SERVER": "2"}


class ToolsTogether:
    def __init__(self, count: int = 2) -> None:
        self.barrier = threading.Barrier(count)
        self.most = 0
        self.running = 0
        self.lock = threading.Lock()

    def __call__(self, command: list[str], kwargs: dict) -> None:
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            kwargs["on_progress"](40, 0)
            self.barrier.wait(10)
        finally:
            with self.lock:
                self.running -= 1


class FakeLocalizableMessage:
    def __init__(self, key: str, message: str = "") -> None:
        self.key = key
        self.message = message


class FakeVimFault(Exception):
    """Stand-in for a pyVmomi vim.fault.* SOAP fault, which carries its
    machine-readable identity in faultMessage[].key rather than its Python
    exception type."""

    def __init__(self, msg: str, fault_message_key: str = "") -> None:
        super().__init__(msg)
        self.msg = msg
        self.faultMessage = [FakeLocalizableMessage(fault_message_key, msg)] if fault_message_key else []


class FakeCompletedProcess:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def backed_up(changed_bytes: int = 8192, areas: int = 2) -> str:
    document = {"command": "backup", "status": "ok", "bytes_read": changed_bytes, "ranges_read": areas}
    return f"Data to read: {changed_bytes} bytes in {areas} range(s)\n100%\n{json.dumps(document)}\n"


CHANGE_ID_REFUSED = (
    "failed to query the changed areas of '[datastore1] demo-vm/demo-vm_1.vmdk' through the vSphere API: vSphere "
    "refused change id '52 5d/2': Cannot compute changes for disk demo-vm_1.vmdk: Nonmatching change UUID."
)


def change_id_refused() -> FakeCompletedProcess:
    document = {"command": "backup", "status": "error", "error": CHANGE_ID_REFUSED, "error_code": "change_id_refused"}
    return FakeCompletedProcess(returncode=1, stdout=json.dumps(document), stderr=f"Error: {CHANGE_ID_REFUSED}")


class FakeVCenterNode:
    live_disk_placement: dict[str, object] | None = None
    boot_order_calls: list[dict[str, object]] | None = None
    snapshots_created: list[str] = []
    snapshots_removed: list[str] = []
    snapshot_creations_awaited: ClassVar[list[str]] = []
    attachments: list[dict[str, object]] = []
    created_vms: list[dict[str, object]] = []
    shell_options: ClassVar[list[dict[str, object]]] = []
    created_managed_disks: list[dict[str, object]] = []
    detached_disks: list[dict[str, object]] = []
    deleted_managed_disks: list[str] = []
    destroyed_vms: list[str] = []
    destroyed_vm_requests: list[dict[str, object]] = []
    powered_off_vms: list[str] = []
    powered_on_vms: list[str] = []
    renamed_vms: list[dict[str, object]] = []
    raise_on_rename_vm: Exception | None = None
    adopted_disks: list = []
    disk_uuids_set: list = []
    changed_area_queries: list[dict[str, object]] = []
    change_id_checks: ClassVar[list[dict[str, object]]] = []
    service_type: str = "VirtualCenter"
    management_server: str = ""
    host_cluster: str | None = None
    vm_firmware: str | None = "bios"
    cbt_enable_calls: list[str] = []
    cbt_enabled_result: bool = True
    snapshot_quiesce_requests: list[bool] = []
    quiesce_failure: Exception | None = None
    snapshot_quiesced: bool = True
    tools_status: str = "toolsOk"
    power_state: str = "poweredOn"
    raise_on_query_changed_disk_areas: Exception | None = None
    raise_on_query_for_disk_keys: dict[int, Exception] | None = None
    extra_live_disks: list[dict[str, object]] | None = None
    created_vm_firmware: str | None = None
    host_connected: bool = True
    keepalive_windows: int = 0
    access_lock_held: bool = False
    access_lock_releases: list[dict[str, object]] = []
    relocation_blocks: list[str] = []
    raise_on_release_access_lock: Exception | None = None
    consolidation_needed: bool = False
    raise_on_consolidate: Exception | None = None
    consolidations: list[str] = []
    used_vms: ClassVar[list[dict[str, str]]] = []
    raise_on_use_vm: Exception | None = None
    snapshot_change_ids: list[dict[str, object]] = [
        {
            "disk_label": "Hard disk 1",
            "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
            "change_id": "change-001",
            "uuid": "disk-uuid-1",
            "controller_key": 1000,
            "unit_number": 0,
            "key": 2000,
        }
    ]

    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        port: int = 443,
        verify_ssl: bool = False,
        stop_check: Callable[[], None] | None = None,
        silence: object | None = None,
    ) -> None:
        self.host = host
        self.user = user
        self.password = password
        self.port = port
        self.verify_ssl = verify_ssl
        self.stop_check = stop_check
        self.silence = silence

    def __enter__(self) -> "FakeVCenterNode":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        return None

    @contextmanager
    def session_keepalive(self, interval_seconds: float | None = None):
        # The real node pings vCenter on a background thread so the session
        # survives a long transfer; nothing to keep alive against a fake.
        self.keepalive_windows += 1
        yield

    def connect(self) -> None:
        return None

    def disconnect(self) -> None:
        return None

    def backup(self, task: dict[str, object], progress_callback=None) -> dict[str, object]:
        from python.srv.plugins.vcenter.vcenter_backup import run_vcenter_backup

        return run_vcenter_backup(task, progress_callback=progress_callback)

    def restore(self, task: dict[str, object], progress_callback=None) -> dict[str, object]:
        from python.srv.plugins.vcenter.vcenter_restore import run_vcenter_restore

        return run_vcenter_restore(task, progress_callback=progress_callback)

    @staticmethod
    def new_backup_snapshot_name() -> str:
        return "demo-vm-snapshot"

    def create_backup_snapshot(self, vm_name: str, *, quiesce: bool = True, snapshot_name: str | None = None) -> str:
        self.snapshot_quiesce_requests.append(quiesce)
        if quiesce and self.quiesce_failure is not None:
            raise self.quiesce_failure
        name = snapshot_name or f"{vm_name}-snapshot"
        self.snapshots_created.append(name)
        return name

    def snapshot_consistency(self, vm_name: str, snapshot_name: str) -> dict[str, str | None]:
        quiesced = self.snapshot_quiesced and self.snapshot_quiesce_requests[-1:] == [True]
        return {
            "consistency": "quiesced" if quiesced else "crash_consistent",
            "tools_status": self.tools_status,
            "power_state": self.power_state,
        }

    def get_backup_parameters(self, vm_name: str, snapshot_name: str) -> dict[str, str]:
        return {"vm_moref": "vm-123", "snapshot_moref": "snapshot-456"}

    def ensure_cbt_enabled(self, vm_name: str) -> bool:
        self.cbt_enable_calls.append(vm_name)
        return self.cbt_enabled_result

    def get_snapshot_change_ids(self, vm_name: str, snapshot_name: str) -> list[dict[str, object]]:
        return list(self.snapshot_change_ids)

    def query_changed_disk_areas(
        self,
        vm_name: str,
        snapshot_name: str,
        disk_key: int,
        change_id: str,
    ) -> list[dict[str, int]]:
        self.changed_area_queries.append(
            {
                "vm_name": vm_name,
                "snapshot_name": snapshot_name,
                "disk_key": disk_key,
                "change_id": change_id,
            }
        )
        self._refuse_change_id(disk_key)
        return [{"offset": 0, "length": 4096}, {"offset": 8192, "length": 4096}]

    def check_change_id(self, vm_name: str, snapshot_name: str, disk_key: int, change_id: str) -> None:
        self.change_id_checks.append(
            {
                "vm_name": vm_name,
                "snapshot_name": snapshot_name,
                "disk_key": disk_key,
                "change_id": change_id,
            }
        )
        self._refuse_change_id(disk_key)

    def _refuse_change_id(self, disk_key: int) -> None:
        if FakeVCenterNode.raise_on_query_changed_disk_areas is not None:
            raise FakeVCenterNode.raise_on_query_changed_disk_areas
        if disk_key in (FakeVCenterNode.raise_on_query_for_disk_keys or {}):
            raise FakeVCenterNode.raise_on_query_for_disk_keys[disk_key]

    def get_thumbprint(self) -> str:
        return "AA:BB:CC"

    def get_service_type(self) -> str:
        return self.service_type

    def clustered_host_name(self) -> str | None:
        # Standalone ESXi host that is not part of any cluster.
        return None

    def managed_host(self) -> dict[str, str]:
        return {"management_server": FakeVCenterNode.management_server, "uuid": "4c4c4544-demo"}

    def cluster_of_host(self, uuid: str, address: str) -> str | None:
        return FakeVCenterNode.host_cluster

    def use_vm(self, vm_name: str, **identity: str) -> str:
        FakeVCenterNode.used_vms.append({"vm_name": vm_name, **identity})
        if FakeVCenterNode.raise_on_use_vm is not None:
            raise FakeVCenterNode.raise_on_use_vm
        return "vm-123"

    def vm_host_name(self, vm_name: str) -> str | None:
        return "esx-01.local"

    def ensure_vm_host_connected(self, vm_name: str) -> None:
        if not FakeVCenterNode.host_connected:
            raise RuntimeError(
                f"Cannot start backup for VM '{vm_name}': its ESXi host "
                "'esx-01.local' is disconnected in vCenter, not connected. "
                "Reconnect the host in vCenter (or wait for it to reconnect) and retry the backup."
            )

    def get_vm_disks(self, vm_name: str) -> list[dict[str, object]]:
        return [
            {
                "disk_label": "Hard disk 1",
                "capacity_gb": 40,
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "uuid": "disk-uuid-1",
                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                "source_disk_type_name": "vmfs_thin",
                **(FakeVCenterNode.live_disk_placement or {}),
            },
            *(FakeVCenterNode.extra_live_disks or []),
        ]

    def get_vm_restore_metadata(self, vm_name: str) -> dict[str, object]:
        metadata: dict[str, object] = {
            "name": vm_name,
            "guest_id": "ubuntu64Guest",
            "guest_os": "Ubuntu Linux (64-bit)",
            "num_cpu": 2,
            "memory_mb": 4096,
            "power_state": "poweredOff",
            "source_host": "esx-src.local",
            "network_adapters": [
                {
                    "label": "Network adapter 1",
                    "network": "VM Network",
                    "connected": True,
                }
            ],
        }
        if self.vm_firmware is not None:
            metadata["firmware"] = self.vm_firmware
        return metadata

    def wait_for_snapshot_creation(self, vm_name: str) -> None:
        FakeVCenterNode.snapshot_creations_awaited.append(vm_name)

    def remove_snapshot(self, vm_name: str, snapshot_name: str) -> None:
        self.snapshots_removed.append(snapshot_name)

    def consolidate_disks(self, vm_name: str) -> bool:
        FakeVCenterNode.consolidations.append(vm_name)
        if FakeVCenterNode.raise_on_consolidate is not None:
            raise FakeVCenterNode.raise_on_consolidate
        needed = FakeVCenterNode.consolidation_needed
        FakeVCenterNode.consolidation_needed = False
        return needed

    def block_relocation(self, vm_moref: str) -> None:
        FakeVCenterNode.relocation_blocks.append(vm_moref)

    def release_access_lock(self, vm_name: str, vm_moref: str | None = None) -> bool:
        FakeVCenterNode.access_lock_releases.append({"vm_name": vm_name, "vm_moref": vm_moref})
        if FakeVCenterNode.raise_on_release_access_lock is not None:
            raise FakeVCenterNode.raise_on_release_access_lock
        held = FakeVCenterNode.access_lock_held
        FakeVCenterNode.access_lock_held = False
        return held

    def attach_existing_disk(
        self,
        vm_name: str,
        datastore_path: str,
        disk_label: str | None = None,
        disk_uuid: str | None = None,
        thin_provisioned: bool | None = None,
        eager_zeroed: bool = False,
        placement: dict[str, object] | None = None,
    ) -> dict[str, object]:
        payload = {
            "vm_name": vm_name,
            "datastore_path": datastore_path,
            "disk_label": disk_label,
            "disk_uuid": disk_uuid,
            "thin_provisioned": thin_provisioned,
            "eager_zeroed": eager_zeroed,
            "placement": placement,
            "controller_key": 1000,
            "unit_number": 1,
            "label": disk_label or "Restored disk",
        }
        self.attachments.append(payload)
        return payload

    def create_vm_shell(
        self,
        *,
        vm_name: str,
        host_name: str,
        datastore_name: str,
        config_metadata: dict[str, object],
        disk_layout: list[dict[str, object]] | None = None,
        disk_placements: list[dict[str, object]] | None = None,
        create_disks: bool = True,
        keep_mac_addresses: bool = False,
        add_tpm: bool = True,
    ) -> dict[str, object]:
        self.shell_options.append({"keep_mac_addresses": keep_mac_addresses, "add_tpm": add_tpm})
        disk_paths = [
            str(disk.get("path") or "") or f"[{datastore_name}] {vm_name}/{disk['file_name']}"
            for disk in (disk_layout or [])
        ]
        planned_disks = [
            {"path": path, "controller_type": "pvscsi", "bus": 0, "unit": index, "label": f"Hard disk {index + 1}", "disk_uuid": None, "thin_requested": True}
            for index, path in enumerate(disk_paths)
        ]
        requested_firmware = str(config_metadata.get("firmware") or "bios")
        restored_firmware = self.created_vm_firmware or requested_firmware
        payload = {
            "vm_name": vm_name,
            "host_name": host_name,
            "datastore_name": datastore_name,
            "config_metadata": config_metadata,
            "vm_moref": "vm-restore-001",
            "disk_layout": disk_layout or [],
            "disk_placements": disk_placements,
            "disk_paths": disk_paths,
            "planned_disks": planned_disks,
            "create_disks": create_disks,
            "requested_firmware": requested_firmware,
            "restored_firmware": restored_firmware,
        }
        self.created_vms.append(payload)
        return payload

    def compute_resource_name(self, host_name: str) -> str | None:
        return "Cluster-A"

    def adopt_restored_disk(self, vm_name: str, planned: dict[str, object], vm_moref: str | None = None) -> dict[str, object]:
        FakeVCenterNode.adopted_disks.append({"vm_name": vm_name, "path": planned["path"], "vm_moref": vm_moref})
        return {"path": planned["path"], "controller": "PVSCSI 0", "unit": planned["unit"], "thin": True, "disk_uuid": None}

    def set_disk_uuid(self, path: str, disk_uuid: object, *, host: object = None, vm_name: str | None = None) -> None:
        FakeVCenterNode.disk_uuids_set.append({"path": path, "uuid": disk_uuid, "vm_name": vm_name})

    def apply_boot_order(
        self,
        vm_name: str,
        boot_order: list[dict[str, object]],
        *,
        network_adapters: list[dict[str, object]] | None = None,
        vm_moref: str | None = None,
    ) -> list[dict[str, object]]:
        FakeVCenterNode.boot_order_calls.append(
            {"vm_name": vm_name, "boot_order": boot_order, "network_adapters": network_adapters, "vm_moref": vm_moref}
        )
        return [
            {"device": "Hard disk 1 (PVSCSI 0:0)", "restored": True, "reason": None},
            {"device": "CD/DVD drive", "restored": False, "reason": "the restored VM has no CD/DVD drive"},
        ]

    def create_managed_disk(
        self,
        *,
        datastore_name: str,
        disk_path: str,
        capacity_gb: float,
        disk_type_code: int = VddkDiskType.VMFS_THIN,
        eager_zeroed: bool = False,
    ) -> dict[str, object]:
        payload = {
            "datastore_name": datastore_name,
            "disk_path": disk_path,
            "capacity_gb": capacity_gb,
            "disk_type_code": disk_type_code,
            "eager_zeroed": eager_zeroed,
        }
        self.created_managed_disks.append(payload)
        return payload

    def detach_disk(self, vm_name: str, datastore_path: str) -> bool:
        self.detached_disks.append({"vm_name": vm_name, "datastore_path": datastore_path})
        return True

    def delete_managed_disk(self, disk_path: str) -> None:
        self.deleted_managed_disks.append(disk_path)

    def destroy_vm(self, vm_name: str, vm_moref: str | None = None) -> None:
        self.destroyed_vm_requests.append({"vm_name": vm_name, "vm_moref": vm_moref})
        self.destroyed_vms.append(vm_name)

    def power_off_vm(self, vm_name: str, vm_moref: str | None = None) -> dict[str, object]:
        self.powered_off_vms.append(vm_name)
        return {"vm_name": vm_name, "vm_moref": vm_moref or "vm-restore-001", "power_state": "poweredOff", "changed": True}

    def power_on_vm(self, vm_name: str, vm_moref: str | None = None) -> dict[str, object]:
        self.powered_on_vms.append(vm_name)
        return {"vm_name": vm_name, "vm_moref": vm_moref or "vm-restore-001", "power_state": "poweredOn", "changed": True}

    def rename_vm(self, vm_name: str, new_name: str, vm_moref: str | None = None) -> dict[str, object]:
        if FakeVCenterNode.raise_on_rename_vm is not None:
            raise FakeVCenterNode.raise_on_rename_vm
        self.renamed_vms.append({"from": vm_name, "to": new_name, "vm_moref": vm_moref})
        return {"vm_name": new_name, "vm_moref": vm_moref or "vm-restore-001", "previous_name": vm_name, "changed": True}

    def _get_vm(self, vm_name: str):
        return types.SimpleNamespace(_moId="vm-123")


# abr-vmdk-tool is built in the separate abr-vmdk-tools repository and is never
# present in this checkout, so tests point tool_path at a file that always is:
# run_capped is mocked, and only the existence check looks at the path.
EXISTING_TOOL_PATH = str(pathlib.Path(__file__).resolve())


def abr_artifact_path(command: list[str]) -> pathlib.Path:
    """Where file-mode abr-vmdk-tool would write the artifact for this command.

    Read out of the command rather than assumed at a fixed index: the options
    are order-independent, and a stale index silently drops the stand-in file
    somewhere else instead of failing.
    """
    folder = command[command.index("--folder") + 1]
    name = command[command.index("--name") + 1]
    return pathlib.Path(folder) / name


def _written_manifest(result: dict) -> dict:
    """The manifest a backup session wrote, as the catalog keeps it: no manifest.json is written."""
    from python.srv.services import session_manifests

    return session_manifests.stored_manifest(result["result"]["point_id"])


class TaskExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        # The backup-completion manifest write mirrors itself into the abr
        # metadata store via `meta_save` (best-effort). Stub it out so
        # tests exercise the mock, not a real abr-vmdk-tool subprocess.
        run_disk_tool_patcher = patch(
            "python.srv.services.session_manifests.save_metadata",
            return_value=None,
        )
        self.run_disk_tool_mock = run_disk_tool_patcher.start()
        self.addCleanup(run_disk_tool_patcher.stop)
        self.enterContext(patch("python.srv.services.session_manifests.INDEX_READ_PAUSE_SECONDS", 0))
        self.enterContext(patch.dict("os.environ", ONE_DISK_AT_A_TIME))

        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        BACKUPS.clear()
        FakeVCenterNode.live_disk_placement = None
        FakeVCenterNode.boot_order_calls = []
        FakeVCenterNode.snapshots_created.clear()
        FakeVCenterNode.snapshots_removed.clear()
        FakeVCenterNode.attachments.clear()
        FakeVCenterNode.created_vms.clear()
        FakeVCenterNode.shell_options.clear()
        FakeVCenterNode.created_managed_disks.clear()
        FakeVCenterNode.detached_disks.clear()
        FakeVCenterNode.deleted_managed_disks.clear()
        FakeVCenterNode.destroyed_vms.clear()
        FakeVCenterNode.snapshot_creations_awaited.clear()
        FakeVCenterNode.used_vms.clear()
        FakeVCenterNode.raise_on_use_vm = None
        FakeVCenterNode.destroyed_vm_requests.clear()
        FakeVCenterNode.powered_off_vms.clear()
        FakeVCenterNode.powered_on_vms.clear()
        FakeVCenterNode.renamed_vms.clear()
        FakeVCenterNode.raise_on_rename_vm = None
        FakeVCenterNode.adopted_disks.clear()
        FakeVCenterNode.disk_uuids_set.clear()
        FakeVCenterNode.changed_area_queries.clear()
        FakeVCenterNode.change_id_checks.clear()
        FakeVCenterNode.service_type = "VirtualCenter"
        FakeVCenterNode.management_server = ""
        FakeVCenterNode.host_cluster = None
        FakeVCenterNode.vm_firmware = "bios"
        FakeVCenterNode.cbt_enable_calls.clear()
        FakeVCenterNode.cbt_enabled_result = True
        FakeVCenterNode.snapshot_quiesce_requests.clear()
        FakeVCenterNode.quiesce_failure = None
        FakeVCenterNode.snapshot_quiesced = True
        FakeVCenterNode.tools_status = "toolsOk"
        FakeVCenterNode.power_state = "poweredOn"
        FakeVCenterNode.raise_on_query_changed_disk_areas = None
        FakeVCenterNode.raise_on_query_for_disk_keys = None
        FakeVCenterNode.extra_live_disks = None
        FakeVCenterNode.created_vm_firmware = None
        FakeVCenterNode.host_connected = True
        FakeVCenterNode.access_lock_held = False
        FakeVCenterNode.access_lock_releases.clear()
        FakeVCenterNode.relocation_blocks.clear()
        FakeVCenterNode.raise_on_release_access_lock = None
        FakeVCenterNode.consolidation_needed = False
        FakeVCenterNode.raise_on_consolidate = None
        FakeVCenterNode.consolidations.clear()
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            }
        ]
        self.original_vm = {
            "vm_id": "vm-104",
            "host": "esx-01.local",
            "powered_on": True,
            "snapshots": [],
            "consolidation_needed": False,
            "controllers": {"paravirtual:0": 1000},
            "disks": [
                {
                    "slot": "paravirtual:0:0",
                    "position": "scsi:0:0",
                    "controller": "paravirtual:0",
                    "controller_key": 1000,
                    "unit_number": 0,
                    "label": "Hard disk 1",
                    "path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "base": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "",
                    "kind": "plain",
                }
            ],
            "home_datastore": "datastore1",
            "home_folder": "demo-vm",
        }
        self.found_originals: list[dict[str, str]] = []
        self.switched_plans: list[dict[str, object]] = []
        self.settled_configs: list[dict[str, object]] = []
        self.switch_failure: BaseException | None = None
        self.config_result: tuple[list[str], list[str]] | BaseException = ([], [])
        self.held_note = ""
        for name, fake in (
            ("find_original", self._fake_find_original),
            ("describe_vm", self._fake_describe_vm),
            ("switch", self._fake_switch),
            ("settle_config", self._fake_settle_config),
        ):
            handle = patch(f"python.srv.plugins.vcenter.vcenter_inplace.{name}", side_effect=fake)
            handle.start()
            self.addCleanup(handle.stop)

    def _fake_find_original(self, node, *, vm_id, instance_uuid, name):
        self.found_originals.append({"vm_id": vm_id, "instance_uuid": instance_uuid, "name": name})
        return types.SimpleNamespace(name=name)

    def _fake_describe_vm(self, vm):
        return {**self.original_vm, "name": vm.name, "disks": [dict(disk) for disk in self.original_vm["disks"]]}

    def _fake_switch(self, node, plan, wanted, point_id, report, save):
        self.switched_plans.append(json.loads(json.dumps(plan)))
        try:
            if self.switch_failure is not None:
                raise self.switch_failure
            changes, notes = self._fake_settle_config(node, plan["vm_id"], plan["name"], wanted, point_id)
        except BaseException:
            plan["undone"] = True
            report(86, f"Replacing the disks of {plan['name']} failed; it is back as it was", "info")
            raise
        plan["committed"] = True
        save(plan)
        report(86, f"{plan['name']} now uses the restored disks; removing the disk files it used before", "info")
        return {"problems": [], "changes": changes, "notes": notes, "held": self.held_note}

    def _fake_settle_config(self, node, vm_id, name, vm_config, point_id):
        self.settled_configs.append({"vm_id": vm_id, "name": name, "point_id": point_id, "num_cpu": vm_config.get("num_cpu")})
        if isinstance(self.config_result, BaseException):
            raise self.config_result
        return self.config_result

    def tearDown(self) -> None:
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        BACKUPS.clear()

    def _assert_abr_mode_file(self, command: list[str]) -> None:
        """Assert the command carries the consecutive --mode file pair."""
        self.assertIn("--mode", command)
        mode_index = command.index("--mode")
        self.assertEqual(command[mode_index + 1], "file")

    def _register_backup_point(
        self,
        point_id: str,
        manifest_path: "pathlib.Path | str",
        *,
        parent_point_id: str | None = None,
    ) -> dict[str, object]:
        """Register an in-memory restore point used by the .abr restore path."""
        point = {
            "id": point_id,
            "parent_point_id": parent_point_id,
            "artifact": {"manifest_path": str(manifest_path)},
        }
        BACKUPS[point_id] = point
        return point

    def test_mock_backup_tasks_still_use_mock_worker(self) -> None:
        HYPERVISORS["hv-mock"] = {"id": "hv-mock", "kind": "mock"}
        task = {
            "id": "task-mock",
            "status": "queued",
            "task_type": "backup",
            "hypervisor_id": "hv-mock",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-1",
            "parameters": {"duration_seconds": 0.01},
        }

        result = run_task(task, simulated_seconds=0.01)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["worker_mode"], "mock-backup-emulator")
        self.assertEqual(result["result"]["operation"], "backup")

    def test_vcenter_backup_task_uses_abr_vmdk_tool_worker(self) -> None:
        FakeVCenterNode.vm_firmware = "efi"
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        progress_updates: list[dict[str, object]] = []
        recorded_commands: list[list[str]] = []
        manifest_payload: dict[str, object] | None = None
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            names_when_run: list[list[str]] = []

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                names_when_run.append([name for update in progress_updates for name in update.get("written_backup_names") or []])
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task, progress_callback=progress_updates.append)
            manifest_payload = _written_manifest(result)

        self.assertEqual(result["status"], "completed")
        self.assertIn(recorded_commands[0][recorded_commands[0].index("--name") + 1], names_when_run[0])
        payload = result["result"]
        self.assertEqual(payload["worker_mode"], "vcenter-abr-vmdk-tool")
        self.assertEqual(payload["operation"], "backup")
        self.assertEqual(payload["vm_name"], "demo-vm")
        self.assertEqual(payload["disk_count"], 1)
        # The manifest goes to the disk tool alone: no manifest.json path is recorded for the point
        self.assertNotIn("manifest_path", payload)
        self.assertEqual(payload["point_id"], manifest_payload["point_id"])
        self.assertEqual(payload["vm_config"]["guest_id"], "ubuntu64Guest")
        self.assertEqual(payload["vm_config"]["firmware"], "efi")
        self.assertEqual(payload["disks"][0]["disk_label"], "Hard disk 1")
        self.assertEqual(payload["disks"][0]["source_disk_type_code"], int(VddkDiskType.VMFS_THIN))
        self.assertEqual(payload["disks"][0]["source_disk_type_name"], "vmfs_thin")
        self.assertIsNotNone(manifest_payload)
        self.assertEqual(manifest_payload["vm_config"]["firmware"], "efi")
        self.assertEqual(FakeVCenterNode.snapshots_created, ["demo-vm-snapshot"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        # CBT must be ensured for a FULL backup too (not just incrementals), so the
        # full anchors the chain on a valid CBT baseline. Otherwise later
        # incrementals fail with "Nonmatching change UUID".
        self.assertEqual(FakeVCenterNode.cbt_enable_calls, ["demo-vm"])
        self.assertTrue(any(update.get("stage") == "cbt" for update in progress_updates))
        self.assertTrue(any(update.get("stage") == "transfer" for update in progress_updates))
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[1], "backup")
        backup_name = command[command.index("--name") + 1]
        self.assertTrue(backup_name.endswith("-demo-vm.vmdk"))
        self._assert_abr_mode_file(command)
        self.assertIn("--vm", command)
        self.assertIn("moref=vm-123", command)
        self.assertIn("--snapshot", command)
        self.assertIn("snapshot-456", command)
        self.assertEqual(command[command.index("--vmdk") + 1], "[datastore1] demo-vm/demo-vm.vmdk")
        # The launcher script selects the VDDK, so no bundle path is passed;
        # --libdir does not exist any more and must not come back.
        self.assertNotIn("--libdir", command)
        self.assertEqual(payload["disks"][0]["destination_path"], "")
        self.assertEqual(payload["disks"][0]["abr_backup_name"], backup_name)
        self.assertTrue(payload["disks"][0]["abr_path"])
        self.assertEqual(payload["disks"][0]["storage_mode"], "local")

        self.run_disk_tool_mock.assert_called_once()
        _repository, abr_path, name, text = self.run_disk_tool_mock.call_args.args[:4]
        self.assertEqual((abr_path, name), (payload["disks"][0]["abr_path"], "manifest"))
        self.assertEqual(json.loads(text), manifest_payload)
        # Default compression level (matches the abr-vmdk-tool --compression default).
        self.assertIn("--compression", command)
        self.assertEqual(command[command.index("--compression") + 1], "3")
        self.assertEqual(payload["compression_level"], 3)
        self.assertEqual(manifest_payload["compression_level"], 3)


    def _full_copy_commands_inside_an_incremental(self, *, parent_change_id: str, incremental_fails: bool) -> list[list[str]]:
        default_change_ids = FakeVCenterNode.snapshot_change_ids
        self.addCleanup(setattr, FakeVCenterNode, "snapshot_change_ids", default_change_ids)
        FakeVCenterNode.snapshot_change_ids = [
            {**default_change_ids[0], "datastore_path": "[datastore1] demo-vm/demo-vm-000003.vmdk"}
        ]
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        recorded_commands: list[list[str]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": parent_change_id,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-full-copy-inside-incremental",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "incremental_fallback_full": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                if incremental_fails and "--type" in command:
                    return FakeCompletedProcess(returncode=1, stderr="query changed areas failed")
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)
        self.assertEqual(result["status"], "completed")
        return recorded_commands

    def test_the_full_copy_after_a_failed_incremental_reads_the_snapshots_disk(self) -> None:
        commands = self._full_copy_commands_inside_an_incremental(parent_change_id="parent-change-001", incremental_fails=True)

        self.assertEqual(
            [command[command.index("--vmdk") + 1] for command in commands],
            ["[datastore1] demo-vm/demo-vm-000003.vmdk", "[datastore1] demo-vm/demo-vm-000003.vmdk"],
        )
        self.assertNotIn("--type", commands[1])

    def test_the_full_copy_without_a_cbt_baseline_reads_the_snapshots_disk(self) -> None:
        commands = self._full_copy_commands_inside_an_incremental(parent_change_id="", incremental_fails=False)

        self.assertEqual(len(commands), 1)
        self.assertNotIn("--type", commands[0])
        self.assertEqual(commands[0][commands[0].index("--vmdk") + 1], "[datastore1] demo-vm/demo-vm-000003.vmdk")

    def test_a_first_full_with_cbt_just_turned_on_under_a_user_snapshot_reads_the_current_data(self) -> None:
        default_change_ids = FakeVCenterNode.snapshot_change_ids
        self.addCleanup(setattr, FakeVCenterNode, "snapshot_change_ids", default_change_ids)
        FakeVCenterNode.snapshot_change_ids = [
            {**default_change_ids[0], "datastore_path": "[datastore1] demo-vm/demo-vm-000001.vmdk", "change_id": ""}
        ]
        FakeVCenterNode.cbt_enabled_result = False
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {"host": "vc.local", "port": 443, "verify_ssl": False,
                         "credentials": {"username": "administrator", "password": "secret"}},
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine", "external_id": "vm-uuid-1", "name": "demo-vm", "payload": {},
            }
        }
        recorded_commands: list[list[str]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-first-full-cbt-off-user-snapshot",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH, "active_full": True},
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.cbt_enable_calls, ["demo-vm"])
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[command.index("--vmdk") + 1], "[datastore1] demo-vm/demo-vm-000001.vmdk")
        self.assertNotIn("--change-id", command)

    def test_a_full_backup_reads_the_disk_of_its_own_snapshot_when_the_vm_already_has_one(self) -> None:
        default_change_ids = FakeVCenterNode.snapshot_change_ids
        self.addCleanup(setattr, FakeVCenterNode, "snapshot_change_ids", default_change_ids)
        FakeVCenterNode.snapshot_change_ids = [
            {**default_change_ids[0], "datastore_path": "[datastore1] demo-vm/demo-vm-000002.vmdk"}
        ]
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        recorded_commands: list[list[str]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-prior-snapshot",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[command.index("--vmdk") + 1], "[datastore1] demo-vm/demo-vm-000002.vmdk")
        self.assertEqual(result["result"]["disks"][0]["datastore_path"], "[datastore1] demo-vm/demo-vm.vmdk")
    def _run_backup_for_access_lock(self, fake_run) -> tuple[dict[str, object], list[dict[str, object]]]:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        progress_updates: list[dict[str, object]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-access-lock",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH, "vm_name": "demo-vm"},
            }
            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task, progress_callback=progress_updates.append)
        return result, progress_updates

    @staticmethod
    def _access_lock_records(progress_updates: list[dict[str, object]]) -> list[object]:
        return [update["access_lock"] for update in progress_updates if "access_lock" in update]

    @staticmethod
    def _progress_messages(progress_updates: list[dict[str, object]]) -> str:
        return " ".join(str(update.get("message") or "") for update in progress_updates)

    def test_a_backup_that_fails_mid_transfer_lifts_the_relocation_block_the_mover_left(self) -> None:
        FakeVCenterNode.access_lock_held = True

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            return FakeCompletedProcess(returncode=1, stderr="Error: failed to read disk data: The server refused connection")

        result, progress_updates = self._run_backup_for_access_lock(fake_run)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(FakeVCenterNode.access_lock_releases, [{"vm_name": "demo-vm", "vm_moref": "vm-123"}])
        self.assertIn("Lifted the block on relocating VM demo-vm", self._progress_messages(progress_updates))
        records = self._access_lock_records(progress_updates)
        self.assertEqual(records[0], {"vm_name": "demo-vm", "vm_moref": "vm-123", "endpoint": "vCenter"})
        self.assertIsNone(records[-1])
        self.assertFalse(any(update.get("warning") for update in progress_updates))
        self.assertTrue(
            any(
                update.get("stage") == "cleanup"
                and str(update.get("message") or "").startswith("The backup failed (")
                and str(update.get("message") or "").endswith("); cleaning up before the session ends")
                for update in progress_updates
            )
        )

    def test_a_stopped_backup_lifts_the_relocation_block_too(self) -> None:
        FakeVCenterNode.access_lock_held = True

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            raise ProcessCancelled("cancellation requested")

        result, progress_updates = self._run_backup_for_access_lock(fake_run)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(len(FakeVCenterNode.access_lock_releases), 1)
        self.assertIsNone(self._access_lock_records(progress_updates)[-1])

    def test_a_successful_backup_checks_the_vm_once_and_clears_its_record(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            return FakeCompletedProcess(returncode=0, stdout="ok")

        result, progress_updates = self._run_backup_for_access_lock(fake_run)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.access_lock_releases, [{"vm_name": "demo-vm", "vm_moref": "vm-123"}])
        self.assertNotIn("Lifted the block", self._progress_messages(progress_updates))
        self.assertIsNone(self._access_lock_records(progress_updates)[-1])

    def test_a_block_that_cannot_be_lifted_is_reported_and_kept_for_the_retry(self) -> None:
        FakeVCenterNode.access_lock_held = True
        FakeVCenterNode.raise_on_release_access_lock = RuntimeError("vCenter is unreachable")

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            return FakeCompletedProcess(returncode=1, stderr="Error: failed to read disk data")

        result, progress_updates = self._run_backup_for_access_lock(fake_run)

        self.assertEqual(result["status"], "failed")
        self.assertIn("Disk backup failed", result["result"]["message"])
        warnings = [update["warning"] for update in progress_updates if update.get("warning")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Could not lift the block on relocating VM demo-vm", warnings[0]["message"])
        self.assertIn("vCenter is unreachable", warnings[0]["message"])
        self.assertIn("keeps retrying", warnings[0]["message"])
        self.assertEqual(
            self._access_lock_records(progress_updates)[-1],
            {"vm_name": "demo-vm", "vm_moref": "vm-123", "retry_noted": True, "endpoint": "vCenter"},
        )

    def test_a_successful_backup_still_completes_when_the_block_cannot_be_checked(self) -> None:
        FakeVCenterNode.raise_on_release_access_lock = RuntimeError("vCenter is unreachable")

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            return FakeCompletedProcess(returncode=0, stdout="ok")

        result, progress_updates = self._run_backup_for_access_lock(fake_run)

        self.assertEqual(result["status"], "completed")
        self.assertTrue(self._access_lock_records(progress_updates)[-1]["retry_noted"])

    def test_a_backup_that_fails_mid_transfer_consolidates_the_disks_its_snapshot_left(self) -> None:
        FakeVCenterNode.consolidation_needed = True

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            return FakeCompletedProcess(returncode=1, stderr="Error: failed to read disk data: The server refused connection")

        result, progress_updates = self._run_backup_for_access_lock(fake_run)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(FakeVCenterNode.consolidations, ["demo-vm"])
        self.assertIn("Consolidated the disks of VM demo-vm", self._progress_messages(progress_updates))
        self.assertFalse(any(update.get("warning") for update in progress_updates))

    def test_a_consolidation_that_fails_after_a_lost_transfer_is_a_session_warning(self) -> None:
        FakeVCenterNode.raise_on_consolidate = RuntimeError("Unable to access file since it is locked")

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            return FakeCompletedProcess(returncode=1, stderr="Error: failed to read disk data")

        result, progress_updates = self._run_backup_for_access_lock(fake_run)

        self.assertEqual(result["status"], "failed")
        self.assertIn("Disk backup failed", result["result"]["message"])
        warnings = [update["warning"] for update in progress_updates if update.get("warning")]
        self.assertEqual([warning["code"] for warning in warnings], ["consolidation_needed"])
        self.assertIn("VM demo-vm needs disk consolidation", warnings[0]["message"])
        self.assertIn("Unable to access file since it is locked", warnings[0]["message"])

    def test_a_successful_backup_consolidates_a_vm_its_snapshot_left_on_delta_disks(self) -> None:
        FakeVCenterNode.consolidation_needed = True

        result, progress_updates = self._run_backup_for_access_lock(
            lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok")
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.consolidations, ["demo-vm"])
        self.assertIn("Consolidated the disks of VM demo-vm", self._progress_messages(progress_updates))

    def test_a_vm_that_needs_no_consolidation_is_checked_once_and_says_nothing(self) -> None:
        result, progress_updates = self._run_backup_for_access_lock(
            lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok")
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.consolidations, ["demo-vm"])
        self.assertNotIn("Consolidated", self._progress_messages(progress_updates))
        self.assertFalse(any(update.get("warning") for update in progress_updates))

    def test_a_backup_refused_before_its_snapshot_never_consolidates(self) -> None:
        FakeVCenterNode.host_connected = False

        self._run_backup_for_access_lock(lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok"))

        self.assertEqual(FakeVCenterNode.consolidations, [])

    def test_a_backup_refused_before_its_snapshot_never_touches_the_block(self) -> None:
        FakeVCenterNode.host_connected = False

        result, progress_updates = self._run_backup_for_access_lock(
            lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok")
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(FakeVCenterNode.access_lock_releases, [])
        self.assertEqual(self._access_lock_records(progress_updates), [])

    def test_the_block_is_left_alone_while_another_session_works_on_the_vm(self) -> None:
        FakeVCenterNode.access_lock_held = True
        TASKS["restore-in-place"] = {
            "id": "restore-in-place",
            "task_type": "restore",
            "status": "running",
            "hypervisor_id": "hv-vc",
            "parameters": {"target_vm_name": "demo-vm"},
        }
        self.addCleanup(TASKS.pop, "restore-in-place", None)

        result, progress_updates = self._run_backup_for_access_lock(
            lambda command, **kwargs: FakeCompletedProcess(returncode=1, stderr="Error: failed to read disk data")
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(FakeVCenterNode.access_lock_releases, [])
        self.assertEqual(self._access_lock_records(progress_updates)[-1], {"vm_name": "demo-vm", "vm_moref": "vm-123", "endpoint": "vCenter"})

    def test_vcenter_backup_records_real_size_and_compression_ratio_from_the_tool(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        recorded_commands: list[list[str]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-sizes",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(
                    returncode=0,
                    stdout=TOOL_PROGRESS
                    + json.dumps(
                        {
                            "command": "backup",
                            "status": "ok",
                            "raw_data_size": 8_471_179_264,
                            "stored_data_size": 3_016_784_896,
                            "compression_ratio": 0.356124,
                        }
                    ),
                )

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertIn("--json", recorded_commands[0])
        self.assertEqual(payload["logical_bytes"], 8_471_179_264)
        # transferred_bytes is what the mover says it wrote, not the directory
        # scan's guess -- the scan can't see an S3 repository at all.
        self.assertEqual(payload["transferred_bytes"], 3_016_784_896)
        self.assertAlmostEqual(payload["compression_ratio"], 0.356124, places=5)
        disk = payload["disks"][0]
        self.assertEqual(disk["logical_bytes"], 8_471_179_264)
        self.assertEqual(disk["stored_bytes"], 3_016_784_896)
        self.assertAlmostEqual(disk["compression_ratio"], 0.356124, places=5)

    def test_vcenter_backup_keeps_its_own_estimates_when_the_tool_reports_no_sizes(self) -> None:
        # An older mover build prints no result document. The backup must still
        # complete, just without the exact figures.
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-no-sizes",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_backup.run_capped",
                    side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="Done"),
                ):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertIsNone(payload["logical_bytes"])
        self.assertIsNone(payload["compression_ratio"])
        self.assertIsNone(payload["disks"][0]["logical_bytes"])

    def test_vcenter_backup_task_completes_even_if_the_manifest_metadata_mirror_fails(self) -> None:
        self.run_disk_tool_mock.side_effect = StorageToolError("bucket unreachable")
        FakeVCenterNode.vm_firmware = "efi"
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    updates: list[dict] = []
                    result = run_task(task, progress_callback=updates.append)
            manifest_written = self.run_disk_tool_mock.call_args.args[2] == "manifest"

        # The repository did not take the manifest: three tries, then the point is kept with the catalog's copy and
        # the manifest is saved again later
        self.assertEqual(result["status"], "completed")
        self.assertTrue(manifest_written)
        self.assertEqual(self.run_disk_tool_mock.call_count, 3)
        self.assertTrue(result["result"]["manifest_pending"])
        self.assertIn("bucket unreachable", result["result"]["manifest_error"])
        warnings = [update["warning"] for update in updates if isinstance(update.get("warning"), dict)]
        self.assertEqual([warning["code"] for warning in warnings], ["manifest_pending"])
        self.assertIn("bucket unreachable", warnings[0]["message"])
        self.assertEqual(warnings[0]["vm_name"], "demo-vm")

    def test_vcenter_backup_task_fails_cleanly_when_vm_host_is_disconnected(self) -> None:
        FakeVCenterNode.host_connected = False
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-disconnected-host",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                result = run_task(task)

        self.assertEqual(result["status"], "failed")
        message = result["result"]["message"]
        self.assertIn("esx-01.local", message)
        self.assertIn("Reconnect the host", message)
        # No raw vmodl fault dump ("(vmodl.fault...) { dynamicType = ...") should
        # ever reach the task's error message.
        self.assertNotIn("dynamicType", message)
        # The preflight check must reject the job before any snapshot/CBT work
        # is attempted against the unreachable host.
        self.assertEqual(FakeVCenterNode.snapshots_created, [])
        self.assertEqual(FakeVCenterNode.cbt_enable_calls, [])

    def test_vcenter_backup_task_surfaces_real_tool_progress(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        progress_updates: list[dict[str, object]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-progress",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], on_progress=None, **kwargs) -> FakeCompletedProcess:
                if on_progress is not None:
                    on_progress(25, 1)
                    on_progress(75, 2)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task, progress_callback=progress_updates.append)

        self.assertEqual(result["status"], "completed")

        tool_updates = [u for u in progress_updates if "tool_block_index" in u]
        self.assertEqual(len(tool_updates), 2)
        self.assertEqual(tool_updates[0]["tool_block_index"], 1)
        self.assertEqual(tool_updates[1]["tool_block_index"], 2)
        self.assertIn("25%", tool_updates[0]["message"])
        self.assertIn("75%", tool_updates[1]["message"])
        self.assertFalse(tool_updates[0]["log_entry"])
        self.assertFalse(tool_updates[1]["log_entry"])
        disk_progress_values = [int(u["progress"]) for u in tool_updates]
        self.assertTrue(all(25 <= p <= 85 for p in disk_progress_values))
        self.assertLess(disk_progress_values[0], disk_progress_values[1])

    def test_vcenter_backup_task_logs_snapshot_removal_when_stopped_mid_backup(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        class _StoppingProgress:
            def __init__(self, stop_after: int) -> None:
                self.calls: list[dict[str, object]] = []
                self.stop_after = stop_after

            def __call__(self, update: dict[str, object]) -> None:
                self.calls.append(update)
                if len(self.calls) >= self.stop_after:
                    raise TaskStopRequested("Session stop requested")

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        progress = _StoppingProgress(stop_after=5)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-stop",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task, progress_callback=progress)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        messages = [str(update.get("message") or "") for update in progress.calls]
        self.assertTrue(
            any("Removing snapshot" in message for message in messages),
            f"expected a 'Removing snapshot' log entry, got: {messages}",
        )

    def _register_vcenter_hypervisor(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

    def _run_backup(self, task_id: str, progress_callback, **parameters) -> dict[str, object]:
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": task_id,
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                    **parameters,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                self.tool_commands.append(list(command))
                if "backup" in command:
                    limits = ("timeout", "stall_seconds", "storage_stall_seconds")
                    self.tool_limits.append({name: kwargs.get(name) for name in limits})
                    if getattr(self, "tool_error", None) is not None:
                        raise self.tool_error
                return FakeCompletedProcess(returncode=0, stdout="ok")

            self.tool_commands: list[list[str]] = []
            self.tool_limits: list[dict[str, object]] = []
            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    return run_task(task, progress_callback=progress_callback)

    def test_a_backup_over_soap_reads_its_disks_through_the_soap_api(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []

        result = self._run_backup("task-soap-backup", updates.append, vsphere_transport="soap")

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["vsphere_transport"], "soap")
        self.assertIsNone(result["result"]["transport_mode"])
        [command] = [command for command in self.tool_commands if "backup" in command]
        self.assertEqual(command[command.index("--api") + 1], "soap")
        self.assertNotIn("--transport", command)
        self.assertIn("--snapshot", command)
        self.assertIn("Disks are read over the vSphere SOAP API", [update.get("message") for update in updates])

    def test_a_backup_over_vddk_keeps_its_command_as_it_was(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []

        result = self._run_backup("task-vddk-backup", updates.append)

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["vsphere_transport"], "vddk")
        [command] = [command for command in self.tool_commands if "backup" in command]
        self.assertNotIn("--api", command)
        self.assertEqual(command[command.index("--transport") + 1], "nbdssl")
        self.assertIn("Disks are read over VDDK", [update.get("message") for update in updates])

    def _quiesced_snapshot_on_its_own_delta(self) -> None:
        default_change_ids = FakeVCenterNode.snapshot_change_ids
        self.addCleanup(setattr, FakeVCenterNode, "snapshot_change_ids", default_change_ids)
        FakeVCenterNode.snapshot_change_ids = [
            {**default_change_ids[0], "datastore_path": "[datastore1] demo-vm/demo-vm-000002.vmdk"}
        ]

    def test_a_soap_backup_names_the_disk_by_its_base_file_when_the_snapshot_holds_its_own_delta(self) -> None:
        self._register_vcenter_hypervisor()
        self._quiesced_snapshot_on_its_own_delta()

        result = self._run_backup("task-soap-vss", lambda update: None, vsphere_transport="soap")

        self.assertEqual(result["status"], "completed", result)
        [command] = [command for command in self.tool_commands if "backup" in command]
        self.assertEqual(command[command.index("--vmdk") + 1], "[datastore1] demo-vm/demo-vm.vmdk")
        self.assertEqual(command[command.index("--snapshot") + 1], "snapshot-456")

    def test_a_vddk_backup_still_opens_the_snapshot_disk_file(self) -> None:
        self._register_vcenter_hypervisor()
        self._quiesced_snapshot_on_its_own_delta()

        result = self._run_backup("task-vddk-vss", lambda update: None)

        self.assertEqual(result["status"], "completed", result)
        [command] = [command for command in self.tool_commands if "backup" in command]
        self.assertEqual(command[command.index("--vmdk") + 1], "[datastore1] demo-vm/demo-vm-000002.vmdk")

    def _run_incremental(self, task_id: str, progress_callback, **parameters) -> dict[str, object]:
        with tempfile.TemporaryDirectory() as temp_dir:
            previous = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous.mkdir(parents=True)
            parent_manifest = previous / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "parent-change-001",
                                "destination_path": "",
                                "abr_path": str(previous),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return self._run_backup(
                task_id,
                progress_callback,
                incremental=True,
                destination_dir=temp_dir,
                parent_manifest_path=str(parent_manifest),
                **parameters,
            )

    def test_a_soap_incremental_names_the_disk_by_its_base_file_when_the_snapshot_holds_its_own_delta(self) -> None:
        self._register_vcenter_hypervisor()
        self._quiesced_snapshot_on_its_own_delta()

        result = self._run_incremental("task-soap-vss-incremental", lambda update: None, vsphere_transport="soap")

        self.assertEqual(result["status"], "completed", result)
        [command] = [command for command in self.tool_commands if "backup" in command]
        self.assertEqual(command[command.index("--type") + 1], "incremental")
        self.assertEqual(command[command.index("--vmdk") + 1], "[datastore1] demo-vm/demo-vm.vmdk")

    def test_a_soap_incremental_says_it_reads_the_whole_disk(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import SOAP_INCREMENTAL_NOTE

        self._register_vcenter_hypervisor()
        soap_updates: list[dict[str, object]] = []
        vddk_updates: list[dict[str, object]] = []
        full_updates: list[dict[str, object]] = []

        self._run_incremental("task-soap-incremental-note", soap_updates.append, vsphere_transport="soap")
        self._run_incremental("task-vddk-incremental-note", vddk_updates.append)
        self._run_backup("task-soap-full-note", full_updates.append, vsphere_transport="soap")

        self.assertEqual([u.get("message") for u in soap_updates].count(SOAP_INCREMENTAL_NOTE), 1)
        self.assertNotIn(SOAP_INCREMENTAL_NOTE, [u.get("message") for u in vddk_updates])
        self.assertNotIn(SOAP_INCREMENTAL_NOTE, [u.get("message") for u in full_updates])

    def test_disk_path_for_tool_takes_the_base_file_only_over_soap(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import disk_path_for_tool

        snapshot, base = "[ds] vm/vm-000002.vmdk", "[ds] vm/vm.vmdk"
        self.assertEqual(disk_path_for_tool("soap", snapshot_path=snapshot, base_path=base), base)
        self.assertEqual(disk_path_for_tool("vddk", snapshot_path=snapshot, base_path=base), snapshot)
        self.assertEqual(disk_path_for_tool(None, snapshot_path=snapshot, base_path=base), snapshot)
        self.assertEqual(disk_path_for_tool("soap", snapshot_path=snapshot, base_path=""), snapshot)

    def test_a_backup_puts_its_snapshot_name_on_the_task_and_takes_it_off_again(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []

        result = self._run_backup("task-snapshot-record", updates.append)

        self.assertEqual(result["status"], "completed")
        recorded = [update for update in updates if "backup_snapshot" in update]
        self.assertEqual(
            [update["backup_snapshot"] for update in recorded],
            [{"vm_name": "demo-vm", "name": "demo-vm-snapshot", "vm_moref": "vm-123"}, None],
        )
        self.assertTrue(all(update.get("log_entry") is False for update in recorded))
        created_at = updates.index(recorded[0])
        removed_at = updates.index(recorded[1])
        self.assertLess(created_at, removed_at)
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])

    def _stop_on(self, task_id: str, updates: list[dict[str, object]], matches):
        TASKS[task_id] = {"id": task_id}
        self.addCleanup(TASKS.clear)

        def progress(update: dict[str, object]) -> None:
            updates.append(update)
            if matches(update):
                TASKS[task_id]["cancel_requested"] = True
            if TASKS[task_id].get("cancel_requested"):
                raise TaskStopRequested("Session stop requested")

        return progress

    def test_a_stop_on_the_crash_consistent_warning_removes_the_new_snapshot(self) -> None:
        self._register_vcenter_hypervisor()
        FakeVCenterNode.snapshot_quiesced = False
        FakeVCenterNode.tools_status = "toolsNotRunning"
        updates: list[dict[str, object]] = []
        progress = self._stop_on(
            "task-stop-crash",
            updates,
            lambda update: (update.get("warning") or {}).get("code") == "crash_consistent",
        )

        result = self._run_backup("task-stop-crash", progress)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(FakeVCenterNode.snapshots_created, ["demo-vm-snapshot"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        recorded = [update["backup_snapshot"] for update in updates if "backup_snapshot" in update]
        self.assertEqual(recorded, [{"vm_name": "demo-vm", "name": "demo-vm-snapshot", "vm_moref": "vm-123"}, None])

    def test_a_soap_backup_on_an_esxi_host_without_vcenter_is_refused_before_any_snapshot(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []
        progress = self._stop_on("task-soap-esxi", updates, lambda update: False)

        with patch.object(FakeVCenterNode, "service_type", "HostAgent"):
            result = self._run_backup("task-soap-esxi", progress, vsphere_transport="soap")

        self.assertEqual(result["status"], "failed")
        self.assertIn("ESXi host without vCenter", result["result"]["message"])
        self.assertIn("job edit --transport vddk", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.snapshots_created, [])

    def test_a_vddk_backup_on_an_esxi_host_still_runs(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []
        progress = self._stop_on("task-vddk-esxi", updates, lambda update: False)

        with patch.object(FakeVCenterNode, "service_type", "HostAgent"):
            result = self._run_backup("task-vddk-esxi", progress, vsphere_transport="vddk")

        self.assertNotIn("ESXi host without vCenter", str(result["result"].get("message")))

    def _register_managing_vcenter(self) -> None:
        HYPERVISORS["hv-managing"] = {
            "id": "hv-managing",
            "name": "managing-vcenter",
            "kind": "vcenter",
            "metadata": {
                "host": "192.0.2.10",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }

    def test_a_backup_on_an_esxi_host_its_vcenter_keeps_in_a_cluster_is_refused_before_any_snapshot(self) -> None:
        self._register_vcenter_hypervisor()
        self._register_managing_vcenter()
        updates: list[dict[str, object]] = []
        progress = self._stop_on("task-esxi-cluster", updates, lambda update: False)

        with patch.object(FakeVCenterNode, "service_type", "HostAgent"), patch.object(
            FakeVCenterNode, "management_server", "192.0.2.10"
        ), patch.object(FakeVCenterNode, "host_cluster", "cluster-a"), patch(
            "python.srv.plugins.vcenter.host_cluster.socket.create_connection"
        ):
            result = self._run_backup("task-esxi-cluster", progress, vsphere_transport="vddk")

        self.assertEqual(result["status"], "failed")
        self.assertIn("now belongs to cluster 'cluster-a'", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.snapshots_created, [])

    def test_a_backup_on_an_esxi_host_of_a_vcenter_this_server_does_not_know_still_runs(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []
        progress = self._stop_on("task-esxi-unknown", updates, lambda update: False)

        with patch.object(FakeVCenterNode, "service_type", "HostAgent"), patch.object(
            FakeVCenterNode, "management_server", "192.0.2.99"
        ), self.assertLogs("python.srv.plugins.vcenter.vcenter_backup", level="WARNING") as logs:
            result = self._run_backup("task-esxi-unknown", progress, vsphere_transport="vddk")

        self.assertNotIn("belongs to cluster", str(result["result"].get("message")))
        self.assertEqual(FakeVCenterNode.snapshots_created, ["demo-vm-snapshot"])
        self.assertTrue(any("managed by vCenter 192.0.2.99, which is not registered" in line for line in logs.output))

    def test_the_snapshot_name_is_in_the_task_before_vcenter_is_asked_to_create_it(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []
        progress = self._stop_on("task-name-first", updates, lambda update: False)
        real_create = FakeVCenterNode.create_backup_snapshot
        recorded_at_create: list[object] = []

        def create(node, vm_name: str, *, quiesce: bool = True, snapshot_name: str | None = None) -> str:
            recorded_at_create.extend(update["backup_snapshot"] for update in updates if "backup_snapshot" in update)
            return real_create(node, vm_name, quiesce=quiesce, snapshot_name=snapshot_name)

        with patch.object(FakeVCenterNode, "create_backup_snapshot", create):
            self._run_backup("task-name-first", progress)

        self.assertEqual(recorded_at_create, [{"vm_name": "demo-vm", "name": "demo-vm-snapshot", "vm_moref": "vm-123"}])
        self.assertEqual(FakeVCenterNode.snapshots_created, ["demo-vm-snapshot"])

    def test_a_snapshot_that_fails_to_be_created_is_not_left_recorded(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []
        progress = self._stop_on("task-create-fails", updates, lambda update: False)

        def refuse(node, vm_name: str, *, quiesce: bool = True, snapshot_name: str | None = None) -> str:
            raise RuntimeError("vCenter task failed: The operation is not allowed in the current state.")

        with patch.object(FakeVCenterNode, "create_backup_snapshot", refuse):
            result = self._run_backup("task-create-fails", progress)

        self.assertEqual(result["status"], "failed")
        recorded = [update["backup_snapshot"] for update in updates if "backup_snapshot" in update]
        self.assertEqual(recorded, [{"vm_name": "demo-vm", "name": "demo-vm-snapshot", "vm_moref": "vm-123"}, None])
        self.assertEqual(FakeVCenterNode.snapshots_removed, [])

    def test_a_license_without_backups_is_named_and_not_retried(self) -> None:
        from pyVmomi import vim

        self._register_vcenter_hypervisor()
        said = "Current license or ESXi version prohibits execution of the requested operation."

        def on_the_call(*_args, **_kwargs):
            raise vim.fault.RestrictedVersion(msg=said)

        def in_the_task(*_args, **_kwargs):
            raise RuntimeError(f"vCenter task failed: {said}") from vim.fault.RestrictedVersion(msg=said)

        for step in ("ensure_cbt_enabled", "create_backup_snapshot"):
            for refuse in (on_the_call, in_the_task):
                for service, named in (("HostAgent", "vc.local"), ("VirtualCenter", "esx-07.lab")):
                    with self.subTest(step=step, refuse=refuse.__name__, service=service):
                        updates: list[dict[str, object]] = []
                        with patch.object(FakeVCenterNode, step, refuse), \
                                patch.object(FakeVCenterNode, "get_service_type", lambda node: service), \
                                patch.object(FakeVCenterNode, "vm_host_name", lambda node, vm_name: "esx-07.lab", create=True), \
                                patch("python.srv.plugins.vcenter.vcenter_backup.direct_host_cluster", return_value=None), \
                                patch("python.srv.plugins.vcenter.vcenter_backup._vm_changes_during_backup") as asked:
                            FakeVCenterNode.snapshots_removed = []
                            result = self._run_backup("task-license", updates.append)

                        self.assertEqual((result["status"], result["result"]["failure_kind"]), ("failed", "refused"))
                        self.assertEqual(
                            result["result"]["message"],
                            f"The license of ESXi host {named} does not allow backups: a license that includes them is needed "
                            "(VMware says: Current license or ESXi version prohibits execution of the requested operation)",
                        )
                        [cleanup] = [update["message"] for update in updates if update.get("stage") == "cleanup"]
                        self.assertIn(f"The license of ESXi host {named} does not allow backups", cleanup)
                        self.assertEqual([update["backup_snapshot"] for update in updates if "backup_snapshot" in update][-1:],
                                         [None] if step == "create_backup_snapshot" else [])
                        self.assertEqual((FakeVCenterNode.snapshots_removed, self.tool_commands), ([], []))
                        asked.assert_not_called()

    def test_a_stop_that_arrives_while_the_snapshot_is_created_removes_it(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []
        progress = self._stop_on("task-stop-create", updates, lambda update: False)
        real_create = FakeVCenterNode.create_backup_snapshot

        def create_then_stop(node, vm_name: str, *, quiesce: bool = True, snapshot_name: str | None = None) -> str:
            name = real_create(node, vm_name, quiesce=quiesce, snapshot_name=snapshot_name)
            TASKS["task-stop-create"]["cancel_requested"] = True
            return name

        with patch.object(FakeVCenterNode, "create_backup_snapshot", create_then_stop):
            result = self._run_backup("task-stop-create", progress)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])

    def test_a_stop_that_leaves_vcenter_creating_the_snapshot_waits_for_it_and_removes_it(self) -> None:
        self._register_vcenter_hypervisor()
        TASKS["task-stop-creating"] = {"id": "task-stop-creating"}
        self.addCleanup(TASKS.clear)

        def stop_the_wait(node, vm_name: str, *, quiesce: bool = True, snapshot_name: str | None = None) -> str:
            TASKS["task-stop-creating"]["cancel_requested"] = True
            node.stop_check()
            raise AssertionError("the wait goes on after a stop request")

        with patch.object(FakeVCenterNode, "create_backup_snapshot", stop_the_wait):
            result = self._run_backup("task-stop-creating", lambda update: None)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(FakeVCenterNode.snapshot_creations_awaited, ["demo-vm"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])

    def _lose_the_answer_to_the_snapshot(self, silences: list[object]) -> Callable[..., str]:
        def create(node, vm_name: str, *, quiesce: bool = True, snapshot_name: str | None = None) -> str:
            silences.append(node.silence)
            raise TimeoutError("vcsa.local:443 did not answer within 300s")

        return create

    def test_a_backup_that_loses_the_answer_while_its_snapshot_is_created_waits_for_it_and_removes_it(self) -> None:
        self._register_vcenter_hypervisor()
        silences: list[object] = []

        def remove(node, vm_name: str, snapshot_name: str) -> None:
            silences.append(node.silence)
            FakeVCenterNode.snapshots_removed.append(snapshot_name)

        with (
            patch.object(FakeVCenterNode, "create_backup_snapshot", self._lose_the_answer_to_the_snapshot(silences)),
            patch.object(FakeVCenterNode, "remove_snapshot", remove),
        ):
            result = self._run_backup("task-lost-answer", lambda update: None)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["message"], "vcsa.local:443 did not answer within 300s")
        self.assertEqual(FakeVCenterNode.snapshot_creations_awaited, ["demo-vm"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        # The cleanup knows of the lost answer, so that it does not wait as long for each of its own
        creation, removal = silences
        self.assertIsNotNone(creation)
        self.assertIs(removal, creation)

    def test_a_snapshot_whose_creation_was_not_answered_stays_noted_until_it_is_removed(self) -> None:
        self._register_vcenter_hypervisor()
        updates: list[dict[str, object]] = []
        still_silent = TimeoutError("vcsa.local:443 did not answer within 10s")

        with (
            patch.object(FakeVCenterNode, "create_backup_snapshot", self._lose_the_answer_to_the_snapshot([])),
            patch.object(FakeVCenterNode, "wait_for_snapshot_creation", side_effect=still_silent),
        ):
            result = self._run_backup("task-lost-snapshot", updates.append)

        self.assertEqual(result["status"], "failed")
        noted = [update["backup_snapshot"] for update in updates if "backup_snapshot" in update]
        self.assertEqual([snapshot and snapshot["name"] for snapshot in noted], ["demo-vm-snapshot"])
        warning = next(update["warning"] for update in updates if "warning" in update)
        self.assertEqual(warning["code"], "snapshot_left")
        self.assertIn("did not answer within 10s", warning["message"])

    def test_a_session_can_be_stopped_while_it_signs_in(self) -> None:
        self._register_vcenter_hypervisor()
        TASKS["task-stop-sign-in"] = {"id": "task-stop-sign-in", "cancel_requested": True}
        self.addCleanup(TASKS.clear)

        with patch.object(FakeVCenterNode, "__enter__", lambda node: node.stop_check()):
            result = self._run_backup("task-stop-sign-in", lambda update: None)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(FakeVCenterNode.snapshots_created, [])

    def test_a_stopped_backup_says_which_snapshot_it_could_not_remove(self) -> None:
        self._register_vcenter_hypervisor()
        FakeVCenterNode.snapshot_quiesced = False
        FakeVCenterNode.tools_status = "toolsNotRunning"
        updates: list[dict[str, object]] = []
        progress = self._stop_on(
            "task-stop-left",
            updates,
            lambda update: (update.get("warning") or {}).get("code") == "crash_consistent",
        )

        def refuse(node, vm_name: str, snapshot_name: str) -> None:
            raise RuntimeError("another operation is already in progress.")

        with patch.object(FakeVCenterNode, "remove_snapshot", refuse):
            result = self._run_backup("task-stop-left", progress)

        self.assertEqual(result["status"], "stopped")
        left = [update["warning"] for update in updates if (update.get("warning") or {}).get("code") == "snapshot_left"]
        message = (
            "Backup snapshot demo-vm-snapshot of VM demo-vm could not be removed: "
            "another operation is already in progress. The next backup of this VM removes it"
        )
        self.assertEqual(
            left,
            [{"code": "snapshot_left", "message": message, "vm_name": "demo-vm", "snapshot_name": "demo-vm-snapshot"}],
        )
        recorded = [update["backup_snapshot"] for update in updates if "backup_snapshot" in update]
        self.assertEqual(recorded, [{"vm_name": "demo-vm", "name": "demo-vm-snapshot", "vm_moref": "vm-123"}])

    def _run_backup_whose_snapshot_removal_fails(self, task_id: str, failures: int):
        """Runs a backup whose first snapshot removals fail. Returns its result, progress and discarded backups."""
        self._register_vcenter_hypervisor()
        real_remove = FakeVCenterNode.remove_snapshot
        attempts: list[str] = []
        updates: list[dict[str, object]] = []

        def fail_first(node, vm_name: str, snapshot_name: str) -> None:
            attempts.append(snapshot_name)
            if len(attempts) <= failures:
                raise RuntimeError("vCenter task failed: Another task is already in progress.")
            real_remove(node, vm_name, snapshot_name)

        with patch.object(FakeVCenterNode, "remove_snapshot", fail_first), patch(
            "python.srv.plugins.vcenter.vcenter_backup._discard_task_backups"
        ) as discard:
            result = self._run_backup(task_id, updates.append)
        self.assertEqual(len(attempts), 2)
        return result, updates, discard

    def test_a_complete_backup_is_kept_when_the_first_removal_of_its_snapshot_fails(self) -> None:
        FakeVCenterNode.access_lock_held = True

        result, updates, discard = self._run_backup_whose_snapshot_removal_fails("task-snapshot-busy", 1)

        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(result["result"]["snapshot_removed"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        self.assertEqual(FakeVCenterNode.consolidations, ["demo-vm"])
        self.assertFalse(FakeVCenterNode.access_lock_held)
        self.assertEqual([update["warning"] for update in updates if update.get("warning")], [])
        self.assertIsNone([update["backup_snapshot"] for update in updates if "backup_snapshot" in update][-1])
        discard.assert_not_called()

    def test_a_complete_backup_whose_snapshot_stays_is_kept_with_a_warning(self) -> None:
        result, updates, discard = self._run_backup_whose_snapshot_removal_fails("task-snapshot-stays", 2)

        self.assertEqual(result["status"], "completed", result)
        self.assertFalse(result["result"]["snapshot_removed"])
        self.assertEqual([update["warning"]["code"] for update in updates if update.get("warning")], ["snapshot_left"])
        # The next backup of the VM finds the snapshot by this record
        recorded = [update["backup_snapshot"] for update in updates if "backup_snapshot" in update]
        self.assertEqual(recorded, [{"vm_name": "demo-vm", "name": "demo-vm-snapshot", "vm_moref": "vm-123"}])
        discard.assert_not_called()

    def test_a_backup_and_its_cleanup_work_on_the_vm_of_the_inventory_record(self) -> None:
        self._register_vcenter_hypervisor()
        record = RESOURCES_BY_HV["hv-vc"][("virtual_machine", "vm-uuid-1")]
        record["payload"] = {**record["payload"], "moref": "vm-100", "instance_uuid": "instance-1"}

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("the disks cannot be read")

        with patch.object(FakeVCenterNode, "get_vm_disks", refuse):
            result = self._run_backup("task-own-vm", lambda update: None)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            FakeVCenterNode.used_vms,
            [
                {"vm_name": "demo-vm", "moref": "vm-100", "instance_uuid": "instance-1"},
                {"vm_name": "demo-vm", "moref": "vm-123", "instance_uuid": "instance-1"},
            ],
        )
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])

    def test_a_backup_of_a_vm_that_is_gone_fails_before_any_snapshot(self) -> None:
        self._register_vcenter_hypervisor()
        FakeVCenterNode.raise_on_use_vm = ValueError("VM 'demo-vm' is not on vc.local any more")

        result = self._run_backup("task-vm-gone", lambda update: None)

        self.assertEqual(result["status"], "failed")
        self.assertIn("is not on vc.local any more", str(result.get("message") or result))
        self.assertEqual(FakeVCenterNode.snapshots_created, [])

    def test_a_snapshot_left_on_a_namesake_is_neither_removed_nor_forgotten(self) -> None:
        self._register_vcenter_hypervisor()
        self.addCleanup(TASKS.clear)
        left = {"vm_name": "demo-vm", "name": "FullBackup_namesake", "vm_moref": "vm-999"}
        TASKS["task-namesake"] = {
            "id": "task-namesake",
            "task_type": "backup",
            "status": "failed",
            "hypervisor_id": "hv-vc",
            "result": {"backup_snapshot": dict(left)},
        }

        result = self._run_backup("task-next-backup", lambda update: None)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        self.assertEqual(TASKS["task-namesake"]["result"]["backup_snapshot"], left)

    def test_a_backup_removes_the_snapshot_an_interrupted_backup_left_on_the_same_vm(self) -> None:
        self._register_vcenter_hypervisor()
        self.addCleanup(TASKS.clear)
        TASKS["task-abandoned"] = {
            "id": "task-abandoned",
            "task_type": "backup",
            "status": "failed",
            "hypervisor_id": "hv-vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-uuid-1",
            "parameters": {"vm_name": "demo-vm"},
            "result": {
                "failure_kind": "interrupted",
                "backup_snapshot": {"vm_name": "demo-vm", "name": "FullBackup_1790942477"},
            },
        }
        updates: list[dict[str, object]] = []

        result = self._run_backup("task-next-backup", updates.append)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            FakeVCenterNode.snapshots_removed,
            ["FullBackup_1790942477", "demo-vm-snapshot"],
        )
        self.assertNotIn("backup_snapshot", TASKS["task-abandoned"]["result"])
        self.assertTrue(
            any(
                "left behind by an interrupted backup" in str(update.get("message") or "")
                for update in updates
            ),
            f"expected the session to report the leftover snapshot, got: {updates}",
        )

    def test_a_backup_removes_the_snapshot_a_stopped_backup_could_not_remove(self) -> None:
        self._register_vcenter_hypervisor()
        self.addCleanup(TASKS.clear)
        TASKS["task-stopped"] = {
            "id": "task-stopped",
            "task_type": "backup",
            "status": "stopped",
            "hypervisor_id": "hv-vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-uuid-1",
            "parameters": {"vm_name": "demo-vm"},
            "result": {
                "message": "Session stop requested",
                "backup_snapshot": {"vm_name": "demo-vm", "name": "FullBackup_left"},
            },
        }

        result = self._run_backup("task-next-backup", lambda update: None)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["FullBackup_left", "demo-vm-snapshot"])
        self.assertNotIn("backup_snapshot", TASKS["task-stopped"]["result"])

    def test_a_leftover_snapshot_that_cannot_be_removed_does_not_fail_the_backup(self) -> None:
        self._register_vcenter_hypervisor()
        self.addCleanup(TASKS.clear)
        TASKS["task-abandoned"] = {
            "id": "task-abandoned",
            "task_type": "backup",
            "status": "failed",
            "hypervisor_id": "hv-vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-uuid-1",
            "parameters": {"vm_name": "demo-vm"},
            "result": {"backup_snapshot": {"vm_name": "demo-vm", "name": "FullBackup_locked"}},
        }
        real_remove = FakeVCenterNode.remove_snapshot

        def refuse_the_leftover(node, vm_name: str, snapshot_name: str) -> None:
            if snapshot_name == "FullBackup_locked":
                raise RuntimeError("another operation is already in progress")
            real_remove(node, vm_name, snapshot_name)

        with patch.object(FakeVCenterNode, "remove_snapshot", refuse_the_leftover):
            result = self._run_backup("task-next-backup", lambda update: None)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        self.assertEqual(
            TASKS["task-abandoned"]["result"]["backup_snapshot"],
            {"vm_name": "demo-vm", "name": "FullBackup_locked"},
        )

    def test_a_running_backup_of_the_same_vm_keeps_its_own_snapshot(self) -> None:
        self._register_vcenter_hypervisor()
        self.addCleanup(TASKS.clear)
        TASKS["task-live"] = {
            "id": "task-live",
            "task_type": "backup",
            "status": "running",
            "hypervisor_id": "hv-vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-uuid-1",
            "parameters": {"vm_name": "demo-vm"},
            "result": {"backup_snapshot": {"vm_name": "demo-vm", "name": "FullBackup_live"}},
        }

        result = self._run_backup("task-next-backup", lambda update: None)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        self.assertEqual(
            TASKS["task-live"]["result"]["backup_snapshot"],
            {"vm_name": "demo-vm", "name": "FullBackup_live"},
        )

    def test_vcenter_backup_task_honors_custom_compression_level(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        recorded_commands: list[list[str]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-compression",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "compression_level": 9,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(payload["compression_level"], 9)
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertIn("--compression", command)
        self.assertEqual(command[command.index("--compression") + 1], "9")

    def test_vcenter_backup_task_rejects_out_of_range_compression_level(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-bad-compression",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "compression_level": 10,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["error_type"], "VCenterBackupError")
        self.assertIn("compression_level", result["result"]["message"])

    def test_vcenter_incremental_backup_honors_compression_level(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm-parent.vmdk",
                                "uuid": "N/A",
                                "change_id": "52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37",
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-compression",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "compression_level": 1,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(payload["compression_level"], 1)
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[command.index("--type") + 1], "incremental")
        self.assertIn("--compression", command)
        self.assertEqual(command[command.index("--compression") + 1], "1")

    def test_vcenter_backup_task_omits_encryption_flags_by_default(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        recorded_commands: list[list[str]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-no-encryption",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertFalse(result["result"]["encryption_enabled"])
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertNotIn("--key", command)

    def test_vcenter_backup_task_honors_encryption_settings(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        recorded_commands: list[list[str]] = []
        recorded_stdin: list[str | None] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-encryption",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "encryption_enabled": True,
                    "encryption_key": "hunter2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                recorded_stdin.append(kwargs.get("stdin_text"))
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertTrue(payload["encryption_enabled"])
        self.assertEqual(payload["encryption_algorithm"], 1)
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertNotIn("--key", command)
        self.assertNotIn("hunter2", " ".join(command))
        self.assertIn("--stdin-keys", command)
        self.assertIn("key=hunter2\n", recorded_stdin[0])
        self.assertNotIn("--password", command)
        self.assertIn("password=secret\n", recorded_stdin[0])

    def test_vcenter_backup_task_rejects_encryption_enabled_without_key(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-bad-encryption",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "encryption_enabled": True,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["error_type"], "VCenterBackupError")
        self.assertIn("encryption_key", result["result"]["message"])

    def test_vcenter_incremental_backup_honors_encryption_settings(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []
        recorded_stdin: list[str | None] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm-parent.vmdk",
                                "uuid": "N/A",
                                "change_id": "52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37",
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-encryption",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "encryption_enabled": True,
                    "encryption_key": "hunter2",
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                recorded_stdin.append(kwargs.get("stdin_text"))
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[command.index("--type") + 1], "incremental")
        self.assertNotIn("--key", command)
        self.assertNotIn("hunter2", " ".join(command))
        self.assertIn("--stdin-keys", command)
        self.assertIn("key=hunter2\n", recorded_stdin[0])

    def test_vcenter_disk_backup_task_uses_selected_disk_only(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1-disk-uuid-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                },
            },
        }

        recorded_commands: list[list[str]] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-disk",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "disk",
                "resource_external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                output_path = abr_artifact_path(command)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text("fake-backup", encoding="utf-8")
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["disk_count"], 1)
        self.assertEqual(len(recorded_commands), 1)
        self.assertIn("[datastore1] demo-vm/demo-vm.vmdk", recorded_commands[0])

    def test_vcenter_incremental_backup_stores_changed_blocks_using_parent_manifest(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm-parent.vmdk",
                                "uuid": "N/A",
                                "change_id": "52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37",
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout=backed_up())

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertTrue(payload["incremental"])
        self.assertEqual(payload["backup_mode"], "incremental")
        self.assertTrue(payload["cbt_enabled"])
        self.assertEqual(payload["disk_count"], 1)
        self.assertEqual(payload["disks"][0]["change_id"], "change-001")
        self.assertEqual(
            payload["disks"][0]["previous_change_id"],
            "52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37",
        )
        self.assertEqual(
            payload["disks"][0]["utility_change_id"],
            "52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37",
        )
        self.assertEqual(payload["disks"][0]["utility_change_id_format"], "auto")
        self.assertEqual(payload["disks"][0]["changed_area_count"], 2)
        self.assertEqual(payload["disks"][0]["changed_bytes"], 8192)
        # .abr incrementals chain by backup name + changeId, so there is no
        # parent .vmdk file nor single destination file recorded.
        self.assertEqual(payload["disks"][0]["parent_path"], "")
        self.assertEqual(payload["disks"][0]["destination_path"], "")
        self.assertEqual(payload["disks"][0]["abr_backup_name"], "01-demo-vm.vmdk")
        self.assertEqual(payload["disks"][0]["storage_mode"], "local")
        self.assertEqual(
            FakeVCenterNode.change_id_checks,
            [
                {
                    "vm_name": "demo-vm",
                    "snapshot_name": "demo-vm-snapshot",
                    "disk_key": 2000,
                    "change_id": "52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37",
                }
            ],
        )
        self.assertEqual(FakeVCenterNode.cbt_enable_calls, ["demo-vm"])
        self.assertEqual(FakeVCenterNode.snapshots_created, ["demo-vm-snapshot"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[command.index("--type") + 1], "incremental")
        self.assertNotIn("-parent", command)
        self._assert_abr_mode_file(command)
        self.assertIn("--change-id", command)
        self.assertIn("52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37", command)
        self.assertIn("--transport", command)
        self.assertIn("nbdssl", command)

    def test_vcenter_incremental_backup_can_omit_transport_mode(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "parent-change-001",
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-auto-transport",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "transport_mode": "auto",
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[command.index("--type") + 1], "incremental")
        self._assert_abr_mode_file(command)
        self.assertIn("--vm", command)
        self.assertIn("--snapshot", command)
        self.assertNotIn("--transport", command)
        self.assertNotIn("nbdssl", command)
        self.assertEqual(command[command.index("--vmdk") + 1], "[datastore1] demo-vm/demo-vm.vmdk")

    def test_a_differential_is_taken_against_the_latest_full_and_never_recorded_as_a_full(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            vm_root = pathlib.Path(temp_dir) / "demo-vm"
            full_task_root = vm_root / "task-full"
            full_task_root.mkdir(parents=True, exist_ok=True)
            (full_task_root / "manifest.json").write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "backup_mode": "full",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "full-change-001",
                                "destination_path": "",
                                "abr_path": str(full_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            incremental_task_root = vm_root / "task-incremental"
            incremental_task_root.mkdir(parents=True, exist_ok=True)
            (incremental_task_root / "manifest.json").write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "backup_mode": "incremental",
                        "incremental": True,
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-21T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "incremental-change-002",
                                "destination_path": "",
                                "abr_path": str(incremental_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "incremental",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            BACKUPS["point-full"] = {
                "id": "point-full",
                "full_backup": True,
                "artifact": {"manifest_path": str(full_task_root / "manifest.json"), "backup_root": str(full_task_root)},
            }
            BACKUPS["point-incremental"] = {
                "id": "point-incremental",
                "full_backup": False,
                "parent_point_id": "point-full",
                "artifact": {
                    "manifest_path": str(incremental_task_root / "manifest.json"),
                    "backup_root": str(incremental_task_root),
                },
            }
            task = {
                "id": "task-vcenter-differential",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "differential": True,
                    "parent_point_id": "point-incremental",
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertIn(
            "would hold only the changes since the previous backup for Hard disk 1",
            result["result"]["message"],
        )
        command = recorded_commands[0]
        self.assertEqual(command[command.index("--type") + 1], "incremental")
        self._assert_abr_mode_file(command)
        self.assertIn("--change-id", command)
        self.assertIn("full-change-001", command)
        self.assertNotIn("incremental-change-002", command)

    def test_incremental_and_differential_cannot_both_be_enabled(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-invalid-changed-block-mode",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "differential": True,
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertIn("cannot both be true", result["result"]["message"])

    def test_hostagent_incremental_backup_uses_raw_change_id_by_default(self) -> None:
        FakeVCenterNode.service_type = "HostAgent"
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm-000001.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            }
        ]
        HYPERVISORS["hv-esxi"] = {
            "id": "hv-esxi",
            "kind": "vcenter",
            "metadata": {
                "host": "esxi.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "root", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-esxi"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True)
            parent_vmdk = previous_task_root / "01-demo-vm.vmdk"
            parent_vmdk.write_text("fake-parent", encoding="utf-8")
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37",
                                "destination_path": str(parent_vmdk),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-hostagent-incremental",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-esxi",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                output_path = abr_artifact_path(command)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text("fake-incremental", encoding="utf-8")
                return FakeCompletedProcess(returncode=0, stdout=backed_up())

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(payload["service_type"], "HostAgent")
        self.assertEqual(
            payload["disks"][0]["utility_change_id"],
            "52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37",
        )
        self.assertEqual(
            payload["disks"][0]["utility_datastore_path"],
            "[datastore1] demo-vm/demo-vm-000001.vmdk",
        )
        self.assertEqual(payload["disks"][0]["disk_key"], 2000)
        self.assertEqual(payload["disks"][0]["changed_area_count"], 2)
        self.assertIn("52 03 41 89 5f 66 99 4b-98 d6 70 56 4c f7 b5 72/37", recorded_commands[0])
        self.assertIn("[datastore1] demo-vm/demo-vm-000001.vmdk", recorded_commands[0])

    def test_incremental_backup_can_fallback_to_full_store_when_utility_incremental_fails(self) -> None:
        FakeVCenterNode.service_type = "HostAgent"
        HYPERVISORS["hv-esxi"] = {
            "id": "hv-esxi",
            "kind": "vcenter",
            "metadata": {
                "host": "esxi.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "root", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-esxi"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "parent-change-001",
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-incremental-full-fallback",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-esxi",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "incremental_fallback_full": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                if "--type" in command:
                    return FakeCompletedProcess(returncode=1, stderr="query changed areas failed")
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}),
                patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run),
                patch("python.srv.plugins.vcenter.vcenter_backup.remove_disk_tool_backup") as remove,
                self.assertLogs("python.srv.plugins.vcenter.vcenter_backup", level="ERROR") as logged,
            ):
                result = run_task(task)
                diagnostics = list(pathlib.Path(temp_dir).rglob("*.diagnostics*"))

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(payload["backup_mode"], "incremental-full-fallback")
        self.assertTrue(payload["incremental_full_fallback_used"])
        self.assertNotIn("store_mode", payload["disks"][0])
        # What the failed run answered goes to the server log, not into the repository
        self.assertEqual(diagnostics, [])
        self.assertTrue(any("query changed areas failed" in line for line in logged.output), logged.output)
        self.assertEqual(len(recorded_commands), 2)
        self.assertEqual(recorded_commands[0][recorded_commands[0].index("--type") + 1], "incremental")
        self.assertEqual(recorded_commands[1][1], "backup")
        self.assertNotIn("--type", recorded_commands[1])
        self._assert_abr_mode_file(recorded_commands[1])
        self.assertEqual([call.args[2] for call in remove.call_args_list], [payload["disks"][0]["abr_backup_name"]])
        # A full legacy copy was actually written -- the catalog must record
        # this as a full backup, not the scheduler's original "Incremental".
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "IncrementalFallbackToFull")

    def _two_disk_incremental(
        self,
        *,
        fail_tool_for: str | None = None,
        remove_side_effect: Exception | None = None,
        during_tool=None,
        tool_answer=None,
        progress_callback=None,
        **parameters,
    ) -> tuple[dict[str, object], list[list[str]], object]:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.extra_live_disks = [
            {
                "disk_label": "Hard disk 2",
                "capacity_gb": 16,
                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                "uuid": "disk-uuid-2",
                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                "source_disk_type_name": "vmfs_thin",
            }
        ]
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "disk1-change-002",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            },
            {
                "disk_label": "Hard disk 2",
                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                "change_id": "disk2-restarted/1",
                "uuid": "disk-uuid-2",
                "controller_key": 15000,
                "unit_number": 0,
                "key": 16000,
            },
        ]
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []
        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-full"
            previous_task_root.mkdir(parents=True, exist_ok=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "backup_mode": "full",
                        "created_at": "2026-10-24T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "capacity_gb": 40,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "disk1-change-001",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                            },
                            {
                                "index": 2,
                                "disk_label": "Hard disk 2",
                                "capacity_gb": 16,
                                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                                "uuid": "disk-uuid-2",
                                "change_id": "disk2-change-001",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "02-demo-vm_1.vmdk",
                                "storage_mode": "local",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-two-disks",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "incremental_fallback_full": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "parent_point_id": "point-full",
                    "tool_path": EXISTING_TOOL_PATH,
                    **parameters,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                if during_tool is not None:
                    during_tool(command, kwargs)
                if fail_tool_for and "--type" in command and any(fail_tool_for in part for part in command):
                    return FakeCompletedProcess(returncode=1, stderr="Error: failed to open parent backup")
                answer = tool_answer(command, kwargs) if tool_answer is not None else None
                return answer or FakeCompletedProcess(returncode=0, stdout="Done")

            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}),
                patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run),
                patch(
                    "python.srv.plugins.vcenter.vcenter_backup.remove_disk_tool_backup",
                    side_effect=remove_side_effect,
                ) as remove,
                patch("python.srv.plugins.vcenter.vcenter_backup._backup_still_stored", return_value=True),
            ):
                result = run_task(task, progress_callback=progress_callback)
        return result, recorded_commands, remove

    def test_two_disks_of_a_backup_are_read_at_the_same_time(self) -> None:
        for incremental in (True, False):
            with self.subTest(incremental=incremental), patch.dict("os.environ", TWO_DISKS_AT_A_TIME):
                tools, events = ToolsTogether(), []

                result, commands, _ = self._two_disk_incremental(
                    during_tool=tools,
                    progress_callback=events.append,
                    incremental=incremental,
                    incremental_fallback_full=incremental,
                )

                self.assertEqual(result["status"], "completed", result)
                self.assertEqual((tools.most, len(commands)), (2, 2))
                disks = result["result"]["disks"]
                self.assertEqual([disk["index"] for disk in disks], [1, 2])
                self.assertEqual([disk["disk_label"] for disk in disks], ["Hard disk 1", "Hard disk 2"])
                messages = [str(event.get("message")) for event in events]
                self.assertIn("Backing up 2 of the 2 disks of demo-vm at a time", messages)
                self.assertTrue([text for text in messages if "disk 1/2: 40%, disk 2/2: 40%" in text], messages)
                shown = [event["progress"] for event in events if isinstance(event.get("progress"), int)]
                self.assertEqual(shown, sorted(shown))

    def test_a_backup_blocks_the_relocation_of_the_vm_again_while_a_second_disk_is_still_read(self) -> None:
        both, first_ended = threading.Barrier(2), threading.Event()

        def during(command: list[str], kwargs: dict) -> None:
            kwargs["on_progress"](5, 0)
            both.wait(10)
            if "01-demo-vm.vmdk" not in command:
                self.assertTrue(first_ended.wait(10))

        def blocked(node, vm_moref: str) -> None:
            FakeVCenterNode.relocation_blocks.append(vm_moref)
            first_ended.set()

        with patch.dict("os.environ", TWO_DISKS_AT_A_TIME), patch.object(FakeVCenterNode, "block_relocation", blocked):
            result, _, _ = self._two_disk_incremental(during_tool=during)

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(FakeVCenterNode.relocation_blocks, ["vm-123"])
        self.assertIn({"vm_name": "demo-vm", "vm_moref": "vm-123"}, FakeVCenterNode.access_lock_releases)

    def test_a_disk_that_fails_stops_the_disk_read_beside_it(self) -> None:
        both, stopped = threading.Barrier(2), []

        def during(command: list[str], kwargs: dict) -> None:
            kwargs["on_progress"](5, 0)
            both.wait(10)
            if "01-demo-vm.vmdk" in command:
                raise OSError("the first disk failed")
            for _ in range(200):
                if kwargs["should_cancel"]():
                    stopped.append(command)
                    raise ProcessCancelled("cancellation requested")
                time.sleep(0.05)

        with patch.dict("os.environ", TWO_DISKS_AT_A_TIME):
            result, _, _ = self._two_disk_incremental(during_tool=during, incremental=False, incremental_fallback_full=False)

        self.assertEqual(result["status"], "failed")
        self.assertIn("the first disk failed", result["result"]["message"])
        self.assertEqual(len(stopped), 1)

    def test_a_stop_ends_both_disks_of_a_backup(self) -> None:
        both, stopped = threading.Barrier(2), []

        def during(command: list[str], kwargs: dict) -> None:
            kwargs["on_progress"](5, 0)
            both.wait(10)
            with patch.dict(TASKS, {"task-vcenter-two-disks": {"cancel_requested": True}}):
                self.assertTrue(kwargs["should_cancel"]())
                both.wait(10)
            stopped.append(command)
            raise ProcessCancelled("cancellation requested")

        with patch.dict("os.environ", TWO_DISKS_AT_A_TIME):
            result, _, _ = self._two_disk_incremental(during_tool=during, incremental=False, incremental_fallback_full=False)

        self.assertEqual(result["status"], "stopped", result)
        self.assertEqual(len(stopped), 2)
        self.assertEqual(FakeVCenterNode.snapshots_created, FakeVCenterNode.snapshots_removed)

    def test_two_disks_read_at_once_are_both_retaken_when_one_cannot_be_stored_as_an_incremental(self) -> None:
        with patch.dict("os.environ", TWO_DISKS_AT_A_TIME):
            result, commands, _ = self._two_disk_incremental(fail_tool_for="02-demo-vm_1.vmdk")

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["resolved_backup_type"], "ActiveFull")
        self.assertEqual(["--type" in command for command in commands[-2:]], [False, False])
        self.assertEqual([disk["index"] for disk in result["result"]["disks"]], [1, 2])

    def test_a_disk_whose_cbt_restarted_makes_the_run_a_full_of_every_disk(self) -> None:
        FakeVCenterNode.raise_on_query_for_disk_keys = {
            16000: FakeVimFault(
                "Error caused by file /vmfs/volumes/uuid/demo-vm/demo-vm_1.vmdk",
                fault_message_key="vim.hostd.vmsvc.cbt.cannotGetChanges",
            )
        }

        result, commands, _ = self._two_disk_incremental()

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual((payload["resolved_backup_type"], payload["resolved_backup_reason"]), ("ActiveFull", "IncrementalFallbackToFull"))
        self.assertIsNone(payload["parent_point_id"])
        self.assertEqual(len(commands), 2)
        for command in commands:
            self.assertEqual(command[1], "backup")
            self.assertNotIn("--type", command)
            self.assertNotIn("--change-id", command)
        self.assertEqual([disk.get("store_mode") for disk in payload["disks"]], [None, None])
        self.assertEqual([disk["change_id"] for disk in payload["disks"]], ["disk1-change-002", "disk2-restarted/1"])

    def test_a_cbt_fault_is_named_by_its_own_message_not_its_repr(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _cbt_fault_text

        described = FakeVimFault("Error caused by file /vmfs/x.vmdk", fault_message_key="vim.hostd.vmsvc.cbt.cannotGetChanges")
        described.faultMessage[0].message = "Cannot compute changes for disk /vmfs/x.vmdk: Nonmatching change UUID."

        self.assertEqual(_cbt_fault_text(described), "Cannot compute changes for disk /vmfs/x.vmdk: Nonmatching change UUID.")
        self.assertEqual(_cbt_fault_text(FakeVimFault("Error caused by file /vmfs/x.vmdk")), "Error caused by file /vmfs/x.vmdk")
        self.assertEqual(_cbt_fault_text(RuntimeError()), "RuntimeError")

    def test_an_incremental_of_two_healthy_disks_stays_incremental_and_asks_cbt_once_per_disk(self) -> None:
        result, commands, _ = self._two_disk_incremental(tool_answer=lambda *_: FakeCompletedProcess(stdout=backed_up()))

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(payload["resolved_backup_type"], "Incremental")
        self.assertEqual(payload["parent_point_id"], "point-full")
        self.assertEqual([disk["store_mode"] for disk in payload["disks"]], ["incremental", "incremental"])
        self.assertEqual([c[c.index("--change-id") + 1] for c in commands], ["disk1-change-001", "disk2-change-001"])
        self.assertEqual(
            [(check["disk_key"], check["change_id"]) for check in FakeVCenterNode.change_id_checks],
            [(2000, "disk1-change-001"), (16000, "disk2-change-001")],
        )
        self.assertEqual(FakeVCenterNode.changed_area_queries, [])
        for disk in payload["disks"]:
            # The list itself can outgrow a catalog document, and nothing reads it
            self.assertNotIn("changed_areas", disk)
            self.assertGreater(disk["changed_area_count"], 0)
            self.assertGreater(disk["changed_bytes"], 0)

    def test_the_counters_of_an_incremental_come_from_what_the_tool_says_it_reads(self) -> None:
        events: list[dict[str, object]] = []

        def answer(command: list[str], kwargs: dict) -> FakeCompletedProcess:
            size = 1000 if any("01-demo-vm.vmdk" in part for part in command) else 4000
            kwargs["on_totals"](size, 3)
            kwargs["on_progress"](50, 0)
            return FakeCompletedProcess(stdout=backed_up(size, 3))

        result, _, _ = self._two_disk_incremental(tool_answer=answer, progress_callback=events.append)

        self.assertEqual(result["status"], "completed", result)
        disks = result["result"]["disks"]
        self.assertEqual([(disk["changed_bytes"], disk["changed_area_count"]) for disk in disks], [(1000, 3), (4000, 3)])
        self.assertEqual(result["result"]["processed_bytes"], 5000)
        told = [(e["changed_bytes"], e["changed_area_count"], e.get("log_entry")) for e in events if "changed_bytes" in e]
        self.assertEqual(told, [(1000, 3, False), (4000, 3, False)])
        half_way = [e["processed_bytes"] for e in events if str(e.get("message")).endswith(": 50%")]
        self.assertEqual(half_way, [500, 3000])

    def test_an_incremental_with_nothing_changed_reads_nothing(self) -> None:
        def answer(command: list[str], kwargs: dict) -> FakeCompletedProcess:
            kwargs["on_totals"](0, 0)
            return FakeCompletedProcess(stdout=backed_up(0, 0))

        result, _, _ = self._two_disk_incremental(tool_answer=answer)

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["resolved_backup_type"], "Incremental")
        self.assertEqual([disk["changed_bytes"] for disk in result["result"]["disks"]], [0, 0])
        self.assertEqual(result["result"]["processed_bytes"], 0)

    def test_a_change_id_refused_only_by_the_tool_makes_the_run_a_full_of_every_disk(self) -> None:
        events: list[dict[str, object]] = []

        def answer(command: list[str], kwargs: dict) -> FakeCompletedProcess | None:
            refused = "--type" in command and any("02-demo-vm_1.vmdk" in part for part in command)
            return change_id_refused() if refused else FakeCompletedProcess(stdout=backed_up())

        result, commands, remove = self._two_disk_incremental(
            tool_answer=answer, progress_callback=events.append, incremental_fallback_full=False
        )

        self.assertEqual(result["status"], "completed", result)
        payload = result["result"]
        self.assertEqual((payload["resolved_backup_type"], payload["resolved_backup_reason"]), ("ActiveFull", "IncrementalFallbackToFull"))
        self.assertIsNone(payload["parent_point_id"])
        self.assertEqual(["--type" in command for command in commands], [True, True, False, False])
        self.assertTrue(remove.called)
        self.assertTrue([e for e in events if "Nonmatching change UUID" in str(e.get("message"))], events)

    def test_any_other_failure_of_the_tool_does_not_make_the_run_a_full(self) -> None:
        document = {"command": "backup", "status": "error", "error": "failed to read disk data"}
        failed = FakeCompletedProcess(returncode=1, stdout=json.dumps(document), stderr="Error: failed to read disk data")

        result, commands, _ = self._two_disk_incremental(tool_answer=lambda *_: failed, incremental_fallback_full=False)

        self.assertEqual(result["status"], "failed")
        self.assertIn("Incremental disk backup failed for [datastore1] demo-vm/demo-vm.vmdk", result["result"]["message"])
        self.assertTrue(all("--type" in command for command in commands))

    def test_a_repository_that_runs_full_is_told_how_much_the_incremental_needed(self) -> None:
        for told, expected in ((True, "needs about 5.0 MiB of changed data"), (False, "ran out of space (1.0 MiB free)")):
            with self.subTest(told=told):

                def answer(command: list[str], kwargs: dict, told: bool = told) -> FakeCompletedProcess:
                    if told:
                        kwargs["on_totals"](5 * 1024**2, 2)
                    return FakeCompletedProcess(returncode=1, stderr="Error: failed to write: No space left on device")

                with (
                    patch("python.srv.plugins.vcenter.vcenter_backup._repository_free_bytes", return_value=1024**2),
                    self.assertLogs("python.srv.plugins.vcenter.vcenter_backup", "ERROR") as logs,
                ):
                    result, _, _ = self._two_disk_incremental(
                        tool_answer=answer,
                        incremental_fallback_full=False,
                    )

                self.assertEqual(result["status"], "failed")
                self.assertIn(expected, result["result"]["message"])
                known = "2 changed area(s) of 5242880 byte(s)" if told else "changed areas not known"
                self.assertIn(known, "\n".join(logs.output))

    def test_a_malformed_change_id_makes_the_run_a_full_before_anything_is_stored(self) -> None:
        malformed = FakeVimFault("A specified parameter was not correct: changeId")
        malformed.invalidProperty = "changeId"
        FakeVCenterNode.raise_on_query_for_disk_keys = {16000: malformed}

        result, commands, _ = self._two_disk_incremental(incremental_fallback_full=False)

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["resolved_backup_type"], "ActiveFull")
        self.assertEqual(["--type" in command for command in commands], [False, False])
        self.assertEqual(FakeVCenterNode.changed_area_queries, [])

    def test_any_other_answer_to_the_check_of_the_change_ids_fails_the_backup(self) -> None:
        for fault in (FakeVimFault("The session is not authenticated."), FakeVimFault("A specified parameter was not correct: startOffset")):
            with self.subTest(fault=fault.msg):
                fault.invalidProperty = "startOffset"
                FakeVCenterNode.raise_on_query_for_disk_keys = {16000: fault}

                result, commands, _ = self._two_disk_incremental()

                self.assertEqual(result["status"], "failed")
                self.assertEqual(commands, [])

    def test_an_incremental_the_tool_cannot_store_is_retaken_as_a_full_of_every_disk(self) -> None:
        result, commands, remove = self._two_disk_incremental(fail_tool_for="02-demo-vm_1.vmdk")

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual((payload["resolved_backup_type"], payload["resolved_backup_reason"]), ("ActiveFull", "IncrementalFallbackToFull"))
        self.assertIsNone(payload["parent_point_id"])
        self.assertEqual(["--type" in command for command in commands], [True, True, False, False])
        self.assertEqual(sorted(call.args[2] for call in remove.call_args_list), ["01-demo-vm.vmdk", "02-demo-vm_1.vmdk"])
        self.assertEqual([disk.get("store_mode") for disk in payload["disks"]], [None, None])

    def test_a_full_that_cannot_be_retaken_fails_and_says_why(self) -> None:
        result, commands, _ = self._two_disk_incremental(
            fail_tool_for="02-demo-vm_1.vmdk", remove_side_effect=StorageToolError("object is locked")
        )

        self.assertEqual(result["status"], "failed")
        message = result["result"]["message"]
        self.assertIn("the incremental of disk [datastore1] demo-vm/demo-vm_1.vmdk failed", message)
        self.assertIn("a full backup could not be taken instead", message)
        self.assertEqual(len(commands), 2)

    def _run_direct_esxi_full_backup(self, stderr: str) -> tuple[dict, list[list[str]]]:
        FakeVCenterNode.service_type = "HostAgent"
        HYPERVISORS["hv-esxi"] = {
            "id": "hv-esxi",
            "kind": "vcenter",
            "metadata": {"host": "esxi.local", "port": 443, "verify_ssl": False, "credentials": {"username": "root", "password": "secret"}},
        }
        RESOURCES_BY_HV["hv-esxi"] = {
            ("virtual_machine", "vm-uuid-1"): {"resource_type": "virtual_machine", "external_id": "vm-uuid-1", "name": "demo-vm", "payload": {}}
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        backups: list[list[str]] = []

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            if len(command) > 1 and command[1] == "backup":
                backups.append(command)
                return FakeCompletedProcess(returncode=1, stderr=stderr)
            return FakeCompletedProcess(returncode=0, stdout="Done")

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-direct-esxi",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-esxi",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }
            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    with self.assertLogs("python.srv.plugins.vcenter.vcenter_backup", level="ERROR"):
                        result = run_task(task)
        return result, backups

    def test_a_direct_esxi_connection_refused_by_vddk_is_not_retried_and_is_explained(self) -> None:
        result, backups = self._run_direct_esxi_full_backup(
            "Error: failed to prepare the virtual machine for access: The command is not supported on remote objects"
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(backups), 1)
        message = result["result"]["message"]
        self.assertIn("backups through a direct ESXi connection (esxi.local) are not supported yet", message)
        self.assertNotIn("prepare the virtual machine", message)

    def test_a_disk_that_fails_on_an_esxi_host_is_not_read_again_with_another_vm_spelling(self) -> None:
        for failure in ("failed to open disk: Unspecified failure", "failed to save data range: No space left on device"):
            with self.subTest(failure=failure):
                result, backups = self._run_direct_esxi_full_backup(f"Error: {failure}")

                self.assertEqual(result["status"], "failed")
                self.assertEqual(len(backups), 1)
                self.assertIn("moref=vm-123", backups[0])
                self.assertIn("--snapshot", backups[0])
                self.assertNotIn("direct ESXi connection", result["result"]["message"])

    def test_vcenter_incremental_backup_without_parent_manifest_falls_back_to_full(self) -> None:
        HYPERVISORS["hv-esxi"] = {
            "id": "hv-esxi",
            "kind": "vcenter",
            "metadata": {
                "host": "esxi.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "root", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-esxi"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "capacity_gb": 40,
                },
            },
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-first-incremental-fallback",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-esxi",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "incremental_fallback_full": True,
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(payload["backup_mode"], "incremental-full-fallback")
        self.assertTrue(payload["incremental_full_fallback_used"])
        # The full-fallback path emits an .abr backup, so the disk artifact is
        # recorded via abr_backup_name rather than a destination .vmdk file.
        self.assertEqual(payload["disks"][0]["destination_path"], "")
        self.assertTrue(str(payload["disks"][0]["abr_backup_name"]).endswith(".vmdk"))
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "IncrementalFallbackToFull")
        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[1], "backup")
        self.assertNotIn("--type", command)
        self._assert_abr_mode_file(command)

    @staticmethod
    def _write_vm_manifest(root: pathlib.Path, folder: str, task_id: str, vm_id: str, created_at: str, **extra) -> pathlib.Path:
        task_root = root / folder / task_id
        task_root.mkdir(parents=True, exist_ok=True)
        manifest_path = task_root / "manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "format_version": 1,
                    "operation": "vm-backup",
                    "vm_name": folder,
                    "vm_external_id": vm_id,
                    "created_at": created_at,
                    "disks": [
                        {
                            "index": 1,
                            "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                            "uuid": "disk-uuid-1",
                            "change_id": f"change-{task_id}",
                            "abr_path": str(task_root),
                            "abr_backup_name": "01-demo-vm.vmdk",
                            "storage_mode": "local",
                        }
                    ],
                    **extra,
                }
            ),
            encoding="utf-8",
        )
        return manifest_path.resolve()

    @staticmethod
    def _catalog_point(point_id: str, manifest_path: pathlib.Path, *, job_id: str | None = None, **extra) -> None:
        BACKUPS[point_id] = {
            "id": point_id,
            "job_id": job_id,
            "repository_id": "repo-1",
            "full_backup": True,
            "origin": {"task_id": manifest_path.parent.name},
            "artifact": {"manifest_path": str(manifest_path), "backup_root": str(manifest_path.parent)},
            **extra,
        }

    def test_an_incremental_reads_the_manifest_of_the_point_its_job_bound(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _resolve_parent_manifest

        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            own = self._write_vm_manifest(root, "demo-vm", "task-x1", "vm-uuid-1", "2026-10-07T10:00:00+00:00")
            self._write_vm_manifest(root, "demo-vm", "task-y1", "vm-uuid-1", "2026-10-07T11:00:00+00:00")
            self._write_vm_manifest(root / "job-y", "vm-uuid-1", "task-y2", "vm-uuid-1", "2026-10-07T12:00:00+00:00")
            self._catalog_point("point-x1", own, job_id="job-x")
            parent, manifest = _resolve_parent_manifest(
                parameters={"parent_point_id": "point-x1"}, vm_name="demo-vm-renamed", vm_external_id="vm-uuid-1"
            )
        self.assertEqual(parent["id"], "point-x1")
        self.assertEqual(manifest["disks"][0]["change_id"], "change-task-x1")

    def test_the_parent_manifest_is_never_searched_for_in_the_repository(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import VCenterBackupError, _resolve_parent_manifest

        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            own = self._write_vm_manifest(root, "demo-vm", "task-x1", "vm-uuid-1", "2026-10-07T10:00:00+00:00")
            self._catalog_point("point-x1", own)
            with patch.object(pathlib.Path, "glob", side_effect=AssertionError("globbed")), patch.object(
                pathlib.Path, "rglob", side_effect=AssertionError("globbed")
            ):
                parent, _manifest = _resolve_parent_manifest(
                    parameters={"parent_point_id": "point-x1"}, vm_name="demo-vm", vm_external_id="vm-uuid-1"
                )
                with self.assertRaises(VCenterBackupError):
                    _resolve_parent_manifest(parameters={}, vm_name="demo-vm", vm_external_id="vm-uuid-1")
        self.assertEqual(parent["id"], "point-x1")

    def test_an_incremental_whose_parent_is_gone_refuses_instead_of_taking_another_backup(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import (
            VCenterBackupError,
            _is_missing_parent_manifest_error,
            _resolve_parent_manifest,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            other = self._write_vm_manifest(root, "demo-vm", "task-y1", "vm-uuid-1", "2026-10-07T11:00:00+00:00")
            foreign = self._write_vm_manifest(root, "other-vm", "task-z1", "vm-uuid-2", "2026-10-07T11:00:00+00:00")
            self._catalog_point("point-gone-file", root / "demo-vm" / "task-x1" / "manifest.json")
            self._catalog_point("point-other-vm", foreign)
            for parameters in (
                {"parent_point_id": "point-not-in-catalog"},
                {"parent_point_id": "point-gone-file"},
                {"parent_point_id": "point-other-vm"},
                {"parent_point_id": None},
                {},
            ):
                with self.subTest(parameters=parameters):
                    with self.assertRaises(VCenterBackupError) as ctx:
                        _resolve_parent_manifest(parameters=parameters, vm_name="demo-vm", vm_external_id="vm-uuid-1")
                    message = str(ctx.exception)
                    self.assertTrue(_is_missing_parent_manifest_error(message))
                    self.assertIn("abr job start --full", message)
                    self.assertIn("demo-vm", message)
                    self.assertNotIn("parent_manifest_path", message)
                    self.assertNotIn(str(other.parent.name), message)

    def test_a_differential_chains_onto_the_full_of_its_parents_chain(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _resolve_parent_manifest

        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            full = self._write_vm_manifest(root, "demo-vm", "task-full", "vm-uuid-1", "2026-10-07T10:00:00+00:00")
            incremental = self._write_vm_manifest(root, "demo-vm", "task-inc", "vm-uuid-1", "2026-10-07T11:00:00+00:00")
            self._catalog_point("point-full", full)
            self._catalog_point("point-inc", incremental, full_backup=False, parent_point_id="point-full")
            base, _manifest = _resolve_parent_manifest(
                parameters={"parent_point_id": "point-inc"}, vm_name="demo-vm", vm_external_id="vm-uuid-1", differential=True
            )
            latest, _manifest = _resolve_parent_manifest(
                parameters={"parent_point_id": "point-inc"}, vm_name="demo-vm", vm_external_id="vm-uuid-1"
            )
        self.assertEqual(base["id"], "point-full")
        self.assertEqual(latest["id"], "point-inc")

    def test_a_session_without_a_parent_starts_its_chain_under_its_job_and_vm(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _resolve_backup_storage_layout, chain_layout

        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            self._write_vm_manifest(root, "demo-vm", "task-old", "vm-uuid-1", "2026-10-07T10:00:00+00:00")
            task = {"id": "task-1", "job_id": "job-1"}
            destination, task_root, abr_path = _resolve_backup_storage_layout(
                task=task, vm_name="demo vm", parameters={"destination_dir": temp_dir}, repository=None, vm_external_id="vm-uuid-1"
            )
            self.assertEqual(task_root, destination / "job-1" / "vm-uuid-1" / "task-1")
            self.assertEqual(abr_path, str(task_root))
            self.assertEqual(chain_layout(task, task_root), "by_id")
            with patch("python.srv.plugins.vcenter.vcenter_backup.is_s3_repository", return_value=True), patch(
                "python.srv.plugins.vcenter.vcenter_backup.extract_s3_config", return_value={"prefix": "tenant"}
            ):
                _root, _s3_root, s3_path = _resolve_backup_storage_layout(
                    task=task, vm_name="demo vm", parameters={"destination_dir": temp_dir},
                    repository={"id": "repo-s3", "type": "s3", "s3": S3_KEYS}, vm_external_id="vm-uuid-1",
                )
            self.assertEqual(s3_path, "tenant/job-1/vm-uuid-1/task-1")

    def test_a_backup_without_a_job_lies_in_the_folder_of_the_vms_name(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _resolve_backup_storage_layout, chain_layout

        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            self._write_vm_manifest(root, "demo-vm", "task-old", "vm-uuid-1", "2026-10-07T10:00:00+00:00")
            task = {"id": "task-1"}
            destination, task_root, _path = _resolve_backup_storage_layout(
                task=task, vm_name="demo vm/renamed", parameters={"destination_dir": temp_dir}, repository=None,
                vm_external_id="vm-uuid-1",
            )
        self.assertEqual(task_root, destination / "demo-vm-renamed" / "task-1")
        self.assertEqual(chain_layout(task, task_root), "by_name")

    def test_an_incremental_lies_in_the_folder_of_its_parent(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _resolve_backup_storage_layout, chain_layout

        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            by_name = self._write_vm_manifest(root, "demo-vm", "task-a", "vm-uuid-1", "2026-10-07T10:00:00+00:00")
            by_id = self._write_vm_manifest(root / "job-1", "vm-uuid-1", "task-b", "vm-uuid-1", "2026-10-07T11:00:00+00:00")
            unrecorded = {"id": "point-c", "job_id": "job-1", "artifact": {}}
            task = {"id": "task-now", "job_id": "job-1"}
            folders = {}
            for label, parent in (
                ("by name", {"id": "point-a", "job_id": "job-1", "artifact": {"backup_root": str(by_name.parent)}}),
                ("by id", {"id": "point-b", "job_id": "job-1", "artifact": {"manifest_path": str(by_id)}}),
                ("no paths", unrecorded),
            ):
                destination, task_root, _path = _resolve_backup_storage_layout(
                    task=task, vm_name="demo-vm-renamed", parameters={"destination_dir": temp_dir}, repository=None,
                    vm_external_id="vm-uuid-1", parent=parent,
                )
                folders[label] = (task_root.relative_to(destination).parts, chain_layout(task, task_root))
        self.assertEqual(folders["by name"], (("demo-vm", "task-now"), "by_name"))
        self.assertEqual(folders["by id"], (("job-1", "vm-uuid-1", "task-now"), "by_id"))
        self.assertEqual(folders["no paths"], (("job-1", "vm-uuid-1", "task-now"), "by_id"))

    def test_an_s3_incremental_keeps_the_prefix_of_its_parent_after_a_rename(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _resolve_backup_storage_layout

        with tempfile.TemporaryDirectory() as temp_dir:
            parent = {"id": "point-a", "job_id": "job-1", "artifact": {"backup_root": f"{temp_dir}/demo-vm/task-full"}}
            with patch("python.srv.plugins.vcenter.vcenter_backup.is_s3_repository", return_value=True), patch(
                "python.srv.plugins.vcenter.vcenter_backup.extract_s3_config", return_value={"prefix": "tenant"}
            ):
                _root, task_root, abr_path = _resolve_backup_storage_layout(
                    task={"id": "task-inc", "job_id": "job-1"}, vm_name="demo-vm-renamed",
                    parameters={"destination_dir": temp_dir}, repository={"id": "repo-s3", "type": "s3", "s3": S3_KEYS},
                    vm_external_id="vm-uuid-1", parent=parent,
                )
        self.assertEqual(task_root.parent.name, "demo-vm")
        self.assertEqual(abr_path, "tenant/demo-vm/task-inc")

    def test_an_incremental_after_a_rename_continues_the_chain(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm-renamed",
                "payload": {},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            full = self._write_vm_manifest(root, "demo-vm", "task-full", "vm-uuid-1", "2026-10-07T10:00:00+00:00", backup_mode="full")
            self._catalog_point("point-full", full)
            task = {
                "id": "task-after-rename",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "parent_point_id": "point-full",
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)
            manifest = _written_manifest(result)

        self.assertEqual(result["status"], "completed", result["result"].get("message"))
        self.assertEqual(result["result"]["resolved_backup_type"], "Incremental")
        self.assertNotIn("parent_manifest_path", manifest["disks"][0])
        self.assertEqual(manifest["parent_point_id"], "point-full")
        self.assertEqual(pathlib.Path(result["result"]["backup_root"]).parent.name, "demo-vm")
        self.assertTrue(any("incremental" in command for command in recorded_commands))

    def _layout_hypervisor(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {"host": "vc.local", "port": 443, "verify_ssl": False,
                         "credentials": {"username": "administrator", "password": "secret"}},
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine", "external_id": "vm-uuid-1", "name": "demo-vm", "payload": {},
            }
        }

    def _run_layout_backup(
        self, temp_dir: str, task_id: str, *, job: dict | None, incremental: bool, parent: str | None = None
    ) -> dict:
        from python.srv.core.mongo_db_wrapper import JOBS

        self._layout_hypervisor()
        if job is not None:
            JOBS[job["id"]] = job
            self.addCleanup(JOBS.pop, job["id"], None)
        task = {
            "id": task_id,
            "status": "queued",
            "task_type": "backup",
            "job_id": job["id"] if job else None,
            "hypervisor_id": "hv-vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-uuid-1",
            "parameters": {
                "incremental": incremental,
                "parent_point_id": parent,
                "resolved_backup_type": "Incremental" if incremental else "ActiveFull",
                "destination_dir": temp_dir,
                "tool_path": EXISTING_TOOL_PATH,
            },
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
            with patch(
                "python.srv.plugins.vcenter.vcenter_backup.run_capped",
                side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="Done"),
            ):
                return run_task(task)

    def test_a_flagged_job_writes_its_full_by_id_and_records_who_it_belongs_to(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            result = self._run_layout_backup(
                temp_dir, "task-new-job", job={"id": "job-1", "name": "Nightly", "storage_layout": "by_id"}, incremental=False
            )
            manifest = _written_manifest(result)
            root = pathlib.Path(temp_dir).resolve()
        self.assertEqual(result["status"], "completed", result["result"].get("message"))
        self.assertEqual(pathlib.Path(result["result"]["backup_root"]), root / "job-1" / "vm-uuid-1" / "task-new-job")
        self.assertEqual(result["result"]["storage_layout"], "by_id")
        self.assertEqual((manifest["storage_layout"], manifest["job_id"], manifest["job_name"]), ("by_id", "job-1", "Nightly"))

    def test_an_existing_jobs_incremental_stays_in_its_chain_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            parent = self._write_vm_manifest(root, "demo-vm", "task-full", "vm-uuid-1", "2026-10-07T10:00:00+00:00", backup_mode="full")
            self._catalog_point("point-full", parent, job_id="job-old")
            result = self._run_layout_backup(
                temp_dir, "task-legacy-inc", job={"id": "job-old", "name": "Old", "storage_layout": "by_id"}, incremental=True,
                parent="point-full",
            )
            manifest = _written_manifest(result)
        self.assertEqual(result["status"], "completed", result["result"].get("message"))
        self.assertEqual(result["result"]["resolved_backup_type"], "Incremental")
        self.assertEqual(result["result"]["storage_layout"], "by_name")
        self.assertEqual(pathlib.Path(result["result"]["backup_root"]).parent.name, "demo-vm")
        self.assertNotIn("parent_manifest_path", manifest["disks"][0])
        self.assertEqual(manifest["parent_point_id"], "point-full")

    def test_an_existing_jobs_next_full_starts_its_chain_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            self._write_vm_manifest(root, "demo-vm", "task-full", "vm-uuid-1", "2026-10-07T10:00:00+00:00", backup_mode="full")
            result = self._run_layout_backup(temp_dir, "task-legacy-full", job={"id": "job-old", "name": "Old"}, incremental=False)
        self.assertEqual(result["status"], "completed", result["result"].get("message"))
        self.assertEqual(result["result"]["storage_layout"], "by_id")
        self.assertEqual(pathlib.Path(result["result"]["backup_root"]).parent, root.resolve() / "job-old" / "vm-uuid-1")

    def test_a_full_starts_its_chain_by_id_even_with_a_parent_bound_by_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = pathlib.Path(temp_dir)
            parent = self._write_vm_manifest(root, "demo-vm", "task-full", "vm-uuid-1", "2026-10-07T10:00:00+00:00", backup_mode="full")
            self._catalog_point("point-full", parent, job_id="job-old")
            result = self._run_layout_backup(
                temp_dir, "task-forced-full", job={"id": "job-old", "name": "Old"}, incremental=False, parent="point-full"
            )
        self.assertEqual(result["status"], "completed", result["result"].get("message"))
        self.assertEqual(pathlib.Path(result["result"]["backup_root"]).parent, root.resolve() / "job-old" / "vm-uuid-1")

    def test_a_session_whose_bound_parent_is_gone_from_the_catalog_lies_under_its_job_and_vm(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _resolve_backup_storage_layout, bound_parent_point

        with tempfile.TemporaryDirectory() as temp_dir:
            destination, task_root, _path = _resolve_backup_storage_layout(
                task={"id": "task-orphan", "job_id": "job-1"}, vm_name="demo-vm",
                parameters={"destination_dir": temp_dir}, repository=None, vm_external_id="vm-uuid-1",
                parent=bound_parent_point({"parent_point_id": "point-deleted"}),
            )
        self.assertEqual(task_root.relative_to(destination).parts, ("job-1", "vm-uuid-1", "task-orphan"))

    def test_two_jobs_of_one_vm_start_their_chains_in_two_folders(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            first = self._run_layout_backup(temp_dir, "task-a", job={"id": "job-a", "name": "A"}, incremental=False)
            second = self._run_layout_backup(temp_dir, "task-b", job={"id": "job-b", "name": "B"}, incremental=False)
            root = pathlib.Path(temp_dir).resolve()
        self.assertEqual(pathlib.Path(first["result"]["backup_root"]).parent, root / "job-a" / "vm-uuid-1")
        self.assertEqual(pathlib.Path(second["result"]["backup_root"]).parent, root / "job-b" / "vm-uuid-1")

    def test_vcenter_incremental_backup_can_query_changed_areas_without_utility_copy(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "parent-change-001",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-query-only",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "query_changed_areas_only": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": "/missing/abr-vmdk-tool",
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="unexpected")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertTrue(payload["incremental"])
        self.assertTrue(payload["query_changed_areas_only"])
        self.assertEqual(payload["disks"][0]["previous_change_id"], "parent-change-001")
        self.assertEqual(payload["disks"][0]["changed_area_count"], 2)
        self.assertEqual(payload["disks"][0]["changed_bytes"], 8192)
        self.assertEqual(payload["disks"][0]["destination_path"], "")
        self.assertEqual(recorded_commands, [])
        self.assertEqual([query["change_id"] for query in FakeVCenterNode.changed_area_queries], ["parent-change-001"])
        self.assertEqual(FakeVCenterNode.change_id_checks, [])

    def test_a_repository_that_stops_answering_ends_the_backup_and_its_snapshot(self) -> None:
        self._register_vcenter_hypervisor()
        self.tool_error = DataPathStalled(1200, on_storage=True)

        result = self._run_backup("task-vcenter-silent-repository", lambda update: None, tool_timeout_seconds=1200)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["error_type"], "VCenterBackupError")
        self.assertIn("The repository did not answer for 1200s while backing up disk 1/1", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, FakeVCenterNode.snapshots_created)

    def test_a_disk_may_take_as_long_as_its_data_moves(self) -> None:
        self._register_vcenter_hypervisor()

        self._run_backup("task-full-limits", lambda update: None, tool_timeout_seconds=1200)
        full = self.tool_limits
        self._run_incremental("task-incremental-limits", lambda update: None)

        self.assertEqual(full, [{"timeout": None, "stall_seconds": 180, "storage_stall_seconds": 1200}])
        self.assertEqual(self.tool_limits, [{"timeout": None, "stall_seconds": 180, "storage_stall_seconds": 900}])

    def _full_backup_read_counters(
        self, sizes: list[dict[str, int] | None], steps: list[list[tuple[int, int]]]
    ) -> tuple[dict, list[dict]]:
        self._register_vcenter_hypervisor()
        events: list[dict] = []
        runs = iter(zip(sizes, steps))

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            if "backup" not in command:
                return FakeCompletedProcess(returncode=0, stdout="ok")
            folder = pathlib.Path(command[command.index("--folder") + 1])
            name = command[command.index("--name") + 1]
            folder.mkdir(parents=True, exist_ok=True)
            data_file = folder / f"{name}.abrd"
            size, ticks = next(runs)
            for percent, stored in ticks:
                with data_file.open("ab") as handle:
                    handle.truncate(stored)
                kwargs["on_progress"](percent, 0)
            (folder / f"{name}.abri").write_bytes(b"abrindex".ljust(6144, b"i"))
            document = {"status": "ok", "raw_data_size": size["raw"], "stored_data_size": size["stored"]} if size else {}
            return FakeCompletedProcess(returncode=0, stdout=TOOL_PROGRESS + json.dumps(document))

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-read-counters",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }
            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": types.SimpleNamespace(VCenterNode=FakeVCenterNode)}),
                patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run),
            ):
                result = run_task(task, progress_callback=events.append)
        return result, events

    @staticmethod
    def _found(stored: int) -> int:
        return max(stored - 4096, 0) * 100 // 101

    def test_a_full_backup_counts_live_the_data_the_tool_stored_and_ends_at_what_it_read(self) -> None:
        gib = 1024**3
        raw, stored = 3 * gib, int(1.5 * gib)

        result, events = self._full_backup_read_counters(
            [{"raw": raw, "stored": stored}], [[(50, gib), (99, stored)]]
        )

        self.assertEqual(result["status"], "completed")
        ticks = [event for event in events if str(event.get("message") or "").endswith("%")]
        self.assertEqual([event["processed_bytes"] for event in ticks], [self._found(gib), self._found(stored)])
        self.assertEqual([event["transferred_bytes"] for event in ticks], [gib, stored])
        self.assertEqual(result["result"]["processed_bytes"], raw)
        self.assertEqual(result["result"]["transferred_bytes"], stored)

    def test_a_mostly_empty_first_disk_never_counts_more_than_the_tool_found(self) -> None:
        gib = 1024**3
        FakeVCenterNode.extra_live_disks = [
            {
                "disk_label": "Hard disk 2",
                "capacity_gb": 2,
                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                "uuid": "disk-uuid-2",
                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                "source_disk_type_name": "vmfs_thin",
            }
        ]
        self.addCleanup(setattr, FakeVCenterNode, "extra_live_disks", None)
        empty_run = [(percent, gib + 27136) for percent in range(10, 100, 10)]

        result, events = self._full_backup_read_counters(
            [{"raw": gib, "stored": gib + 27136}, {"raw": gib // 4, "stored": gib // 4 + 6784}],
            [empty_run, [(50, gib // 8), (99, gib // 4 + 6784)]],
        )

        self.assertEqual(result["status"], "completed")
        final = result["result"]["processed_bytes"]
        self.assertEqual(final, gib + gib // 4)
        for field in ("progress", "processed_bytes", "transferred_bytes"):
            shown = [event[field] for event in events if isinstance(event.get(field), int)]
            self.assertEqual(shown, sorted(shown), field)
        self.assertLessEqual(max(event.get("processed_bytes") or 0 for event in events), final)
        self.assertLessEqual(
            max(event.get("transferred_bytes") or 0 for event in events), result["result"]["transferred_bytes"]
        )
        stored_first = next(event for event in events if event.get("message") == "Stored disk 1/2 to repository")
        self.assertEqual(stored_first["progress"], 55)
        self.assertEqual(stored_first["processed_bytes"], gib)

    def test_a_full_backup_whose_tool_reports_no_sizes_counts_the_disk_capacity(self) -> None:
        result, events = self._full_backup_read_counters([None], [[(50, 4096 * 64)]])

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["processed_bytes"], 40 * 1024**3)
        self.assertLessEqual(max(event.get("processed_bytes") or 0 for event in events), 40 * 1024**3)

    def test_a_session_never_shows_less_than_it_already_showed(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _forward_only

        shown: list[dict] = []
        forward = _forward_only(shown.append)
        for payload in (
            {"progress": 54, "processed_bytes": 10, "transferred_bytes": 7},
            {"progress": 25, "processed_bytes": 4, "transferred_bytes": None},
            {"progress": 60, "processed_bytes": 12, "transferred_bytes": 6, "message": "kept"},
        ):
            forward(payload)

        self.assertEqual([event["progress"] for event in shown], [54, 54, 60])
        self.assertEqual([event["processed_bytes"] for event in shown], [10, 10, 12])
        self.assertEqual([event["transferred_bytes"] for event in shown], [7, None, 7])
        self.assertEqual(shown[-1]["message"], "kept")
        self.assertIsNone(_forward_only(None))

    def test_progress_reporter_emits_live_byte_counters(self) -> None:
        from python.srv.plugins.vcenter.vcenter_backup import _disk_tool_progress_reporter

        GB = 1024**3
        events: list[dict] = []

        # Backup shape: reads are interpolated from the tool's percent, the
        # written side is a real measurement of the repository directory.
        report = _disk_tool_progress_reporter(
            lambda payload: events.append(payload),
            base_progress=25,
            progress_span=60,
            message_prefix="Backing up disk 1/2",
            base_read_bytes=10 * GB,
            disk_total_bytes=40 * GB,
            measure_transferred=lambda: 7 * GB,
        )
        report(50, 0)
        self.assertEqual(events[-1]["processed_bytes"], 30 * GB)  # 10 + half of 40
        self.assertEqual(events[-1]["transferred_bytes"], 7 * GB)  # measured, not derived
        self.assertEqual(events[-1]["progress"], 55)  # 25 + half of 60

        # Restore shape: nothing local to stat, so BOTH sides interpolate.
        events.clear()
        report = _disk_tool_progress_reporter(
            lambda payload: events.append(payload),
            base_progress=20,
            progress_span=55,
            message_prefix="Restoring disk 1/1",
            base_read_bytes=0,
            disk_total_bytes=8 * GB,
            base_sent_bytes=0,
            disk_sent_bytes=40 * GB,
        )
        for pct in (0, 25, 100):
            report(pct, 0)
        self.assertEqual([e["processed_bytes"] for e in events], [0, 2 * GB, 8 * GB])
        self.assertEqual([e["transferred_bytes"] for e in events], [0, 10 * GB, 40 * GB])
        # Monotonic and strictly increasing — a counter that went backwards
        # would make the console hold its last rate instead of showing a new one.
        sent = [e["transferred_bytes"] for e in events]
        self.assertEqual(sent, sorted(sent))

    def test_tool_result_is_read_from_the_json_document_after_the_progress_lines(self) -> None:
        stdout = TOOL_PROGRESS + json.dumps(
            {
                "command": "backup",
                "status": "ok",
                "raw_data_size": 8_471_179_264,
                "stored_data_size": 3_016_784_896,
                "compression_ratio": 0.356124,
            }
        )

        result = _parse_tool_result(stdout)

        self.assertEqual(result["raw_data_size"], 8_471_179_264)
        self.assertEqual(result["stored_data_size"], 3_016_784_896)

    def test_tool_result_ignores_anything_that_is_not_a_successful_document(self) -> None:
        # A failed attempt's document must not contribute sizes: the same
        # variable carries the stdout of every retry, and only the run that
        # actually stored data reports what it wrote.
        failed = json.dumps({"command": "backup", "status": "error", "error": "disk open failed"})
        for stdout in ("", None, "42%\n100%\n", "not json at all", "{oops", failed):
            self.assertEqual(_parse_tool_result(stdout), {})

    def test_accumulated_tool_sizes_sum_per_disk_and_flag_a_gap(self) -> None:
        totals = {"logical": 0, "stored": 0, "complete": True}
        for raw, stored in ((1_000, 400), (3_000, 600)):
            _accumulate_tool_sizes(
                totals,
                json.dumps({"status": "ok", "raw_data_size": raw, "stored_data_size": stored}),
            )

        self.assertEqual((totals["logical"], totals["stored"], totals["complete"]), (4_000, 1_000, True))

        # One silent disk invalidates the run total rather than undercounting it.
        _accumulate_tool_sizes(totals, "no document here")
        self.assertFalse(totals["complete"])

    def test_a_disk_with_nothing_allocated_still_counts_as_reported(self) -> None:
        totals = {"logical": 0, "stored": 0, "complete": True}

        logical, stored = _accumulate_tool_sizes(
            totals, json.dumps({"status": "ok", "raw_data_size": 0, "stored_data_size": 0})
        )

        self.assertEqual((logical, stored), (0, 0))
        self.assertEqual((totals["logical"], totals["stored"], totals["complete"]), (0, 0, True))

    def test_an_empty_disk_beside_one_with_data_contributes_nothing_and_breaks_nothing(self) -> None:
        totals = {"logical": 0, "stored": 0, "complete": True}

        for raw, stored in ((0, 0), (5_724_823_552, 2_090_978_456)):
            _accumulate_tool_sizes(
                totals,
                json.dumps({"status": "ok", "raw_data_size": raw, "stored_data_size": stored}),
            )

        self.assertEqual(
            (totals["logical"], totals["stored"], totals["complete"]),
            (5_724_823_552, 2_090_978_456, True),
        )
        self.assertAlmostEqual(_compression_ratio(totals["logical"], totals["stored"]), 0.365248, places=6)

    def test_a_silent_disk_still_withholds_the_tool_counts(self) -> None:
        totals = {"logical": 0, "stored": 0, "complete": True}

        _accumulate_tool_sizes(
            totals, json.dumps({"status": "ok", "raw_data_size": 0, "stored_data_size": 0})
        )
        _accumulate_tool_sizes(totals, json.dumps({"status": "ok"}))

        self.assertFalse(totals["complete"])

    def test_compression_ratio_is_stored_over_logical_and_none_when_unknowable(self) -> None:
        self.assertAlmostEqual(_compression_ratio(1_000, 250), 0.25)
        # An incompressible backup can store as much as it read; that is a real
        # ratio of 1.0, not a reason to report nothing.
        self.assertAlmostEqual(_compression_ratio(1_000, 1_000), 1.0)
        for logical, stored in ((0, 100), (None, 100), (1_000, None), (-1, 10), (1_000, -1)):
            self.assertIsNone(_compression_ratio(logical, stored))

    def test_vcenter_vm_restore_carries_the_source_disk_uuid_onto_the_new_disks(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {"firmware": "efi", "guest_id": "windows2022srvNext_64Guest"},
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "6000C292-d2c6-df32-2e38-2d46be8d7a29",
                                "capacity_gb": 40,
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            },
                            {
                                "index": 2,
                                "disk_label": "Hard disk 2",
                                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                                "uuid": "N/A",
                                "capacity_gb": 2,
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "02-demo-vm_1.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-vm-uuid", manifest_path)

            task = {
                "id": "task-vcenter-restore-disk-uuid",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-vm-uuid",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        disk_layout = FakeVCenterNode.created_vms[0]["disk_layout"]
        self.assertEqual(len(disk_layout), 2)
        self.assertEqual(disk_layout[0]["disk_uuid"], "6000C292-d2c6-df32-2e38-2d46be8d7a29")
        self.assertEqual(disk_layout[1]["disk_uuid"], "N/A")

    def test_vcenter_vm_restore_gives_each_new_disk_its_source_provisioning(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-prov-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-prov-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {"firmware": "bios", "guest_id": "windows2022srvNext_64Guest"},
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "6000C292-0001",
                                "capacity_gb": 40,
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 7,
                                "source_disk_type_name": "vmfs_thin",
                            },
                            {
                                "index": 2,
                                "disk_label": "Hard disk 2",
                                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                                "uuid": "6000C292-0002",
                                "capacity_gb": 2,
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "02-demo-vm_1.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                                "source_disk_eager_zeroed": False,
                            },
                            {
                                "index": 3,
                                "disk_label": "Hard disk 3",
                                "datastore_path": "[datastore1] demo-vm/demo-vm_2.vmdk",
                                "uuid": "6000C292-0003",
                                "capacity_gb": 2,
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "03-demo-vm_2.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                                "source_disk_eager_zeroed": True,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-vm-prov", manifest_path)

            task = {
                "id": "task-vcenter-restore-provisioning",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-prov-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-vm-prov",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        disk_layout = FakeVCenterNode.created_vms[0]["disk_layout"]
        self.assertEqual([disk["thin_provisioned"] for disk in disk_layout], [True, False, False])
        self.assertEqual([disk["eager_zeroed"] for disk in disk_layout], [False, False, True])
        self.assertEqual(
            [disk["resolved_disk_eager_zeroed"] for disk in result["result"]["disks"]],
            [False, False, True],
        )
        self.assertEqual(
            [disk["resolved_disk_type_name"] for disk in result["result"]["disks"]],
            ["vmfs_thin", "vmfs_flat", "vmfs_flat"],
        )

    def test_vcenter_vm_restore_task_creates_new_vm_and_attaches_restored_disks(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {
                    "num_cpu": 2,
                    "memory_mb": 4096,
                    "guest_os": "Ubuntu Linux (64-bit)",
                },
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "firmware": "efi",
                            "guest_os": "Ubuntu Linux (64-bit)",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [
                                {
                                    "label": "Network adapter 1",
                                    "network": "VM Network",
                                    "connected": True,
                                }
                            ],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-vm-1", manifest_path)

            task = {
                "id": "task-vcenter-restore-vm",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-vm-1",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        payload = result["result"]
        self.assertEqual(payload["status"] if "status" in payload else "completed", "completed")
        self.assertEqual(payload["restore_mode"], "new-vm")
        self.assertEqual(payload["target_vm_name"], "demo-vm-restored")
        self.assertIsNone(payload["disk_type"])
        self.assertEqual(payload["disks"][0]["requested_disk_type"], "original")
        self.assertEqual(payload["disks"][0]["resolved_disk_type_code"], 5)
        self.assertEqual(payload["source_firmware"], "efi")
        self.assertEqual(payload["requested_firmware"], "efi")
        self.assertEqual(payload["restored_firmware"], "efi")
        self.assertEqual(FakeVCenterNode.created_vms[0]["config_metadata"]["firmware"], "efi")
        self.assertEqual(FakeVCenterNode.created_vms[0]["host_name"], "esx-dst.local")
        self.assertEqual(len(FakeVCenterNode.created_vms[0]["disk_layout"]), 1)
        self.assertEqual(len(FakeVCenterNode.created_managed_disks), 0)
        self.assertEqual(len(FakeVCenterNode.attachments), 0)
        command = recorded_commands[0]
        self.assertEqual(command[1], "restore")
        self.assertEqual(command[command.index("--name") + 1], "01-demo-vm.vmdk")
        self._assert_abr_mode_file(command)
        self.assertIn("demo-vm-restored", command[command.index("--vmdk") + 1])
        self.assertEqual(FakeVCenterNode.shell_options, [{"keep_mac_addresses": False, "add_tpm": True}])

    def test_mac_addresses_are_kept_only_on_request(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {"host": "vc.local", "port": 443, "verify_ssl": False, "credentials": {"username": "administrator", "password": "secret"}},
        }
        RESOURCES_BY_HV["hv-vc"] = {}
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        cases = (
            ({"preserve_mac_addresses": True}, {"keep_mac_addresses": True, "add_tpm": True}),
            ({}, {"keep_mac_addresses": False, "add_tpm": True}),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            pathlib.Path(temp_dir, "01-demo-vm.vmdk").write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            disk = {
                "index": 1,
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "abr_path": temp_dir,
                "abr_backup_name": "01-demo-vm.vmdk",
                "storage_mode": "local",
                "store_mode": "full",
                "source_disk_type_code": 5,
                "source_disk_type_name": "vmfs_flat",
            }
            vm_config = {"guest_id": "ubuntu64Guest", "firmware": "efi", "num_cpu": 2, "memory_mb": 4096, "tpm_enabled": True, "network_adapters": []}
            manifest_path.write_text(json.dumps({"vm_name": "demo-vm", "vm_config": vm_config, "disks": [disk]}), encoding="utf-8")
            self._register_backup_point("point-vm-1", manifest_path)
            for index, (extra, expected) in enumerate(cases):
                with self.subTest(extra=extra):
                    FakeVCenterNode.shell_options.clear()
                    task = {
                        "id": f"task-vcenter-restore-mac-{index}",
                        "status": "queued",
                        "task_type": "restore",
                        "hypervisor_id": "hv-vc",
                        "resource_type": "virtual_machine",
                        "resource_external_id": "vm-uuid-1",
                        "parameters": {
                            "manifest_path": str(manifest_path),
                            "point_id": "point-vm-1",
                            "target_vm_name": f"demo-vm-restored-{index}",
                            "target_host_name": "esx-dst.local",
                            "target_datastore_name": "datastore2",
                            "tool_path": EXISTING_TOOL_PATH,
                            **extra,
                        },
                    }
                    with (
                        patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}),
                        patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", return_value=FakeCompletedProcess(returncode=0, stdout="ok")),
                    ):
                        result = run_task(task)
                    self.assertEqual(FakeVCenterNode.shell_options, [expected], result)

    def test_a_restore_stopped_while_the_vm_is_being_made_still_destroys_it(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096, "guest_os": "Ubuntu Linux (64-bit)"},
            }
        }

        class ReportingNode(FakeVCenterNode):
            def create_vm_shell(self, **kwargs):  # type: ignore[override]
                payload = super().create_vm_shell(**kwargs)
                payload["network_adapters"] = list(kwargs["config_metadata"]["network_adapters"])
                return payload

        fake_module = types.SimpleNamespace(VCenterNode=ReportingNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "firmware": "efi",
                            "guest_os": "Ubuntu Linux (64-bit)",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [
                                {"label": "Network adapter 1", "network": "VM Network", "connected": True}
                            ],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-vm-1", manifest_path)

            task = {
                "id": "task-restore-stopped-early",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-vm-1",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            # The window the stop used to slip through: the VM exists, and the
            # first progress update after it is reported raises the stop.
            def stop_once_the_vm_exists(payload: dict) -> None:
                if "Network adapter" in str(payload.get("message") or ""):
                    raise TaskStopRequested("Session stop requested")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped",
                    side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok"),
                ):
                    result = run_task(task, progress_callback=stop_once_the_vm_exists)

        self.assertEqual(result["status"], "stopped")
        self.assertIn("demo-vm-restored", FakeVCenterNode.created_vms[0]["vm_name"])
        self.assertIn("demo-vm-restored", FakeVCenterNode.destroyed_vms)

    def _run_demo_restore(self, node_class, progress_callback=None) -> dict:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096, "guest_os": "Ubuntu Linux (64-bit)"},
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "firmware": "efi",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [
                                {"label": "Network adapter 1", "network": "VM Network", "connected": True}
                            ],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-vm-1", manifest_path)
            task = {
                "id": "task-restore-name-collision",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-vm-1",
                    "target_vm_name": "existing-vm",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }
            fake_module = types.SimpleNamespace(VCenterNode=node_class)
            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped",
                    side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok"),
                ):
                    return run_task(task, progress_callback=progress_callback)

    def test_a_restore_onto_a_name_already_taken_leaves_that_vm_alone(self) -> None:
        class NameTakenNode(FakeVCenterNode):
            def create_vm_shell(self, **kwargs):  # type: ignore[override]
                raise ValueError(f"VM '{kwargs['vm_name']}' already exists on vc.local.")

        result = self._run_demo_restore(NameTakenNode)

        self.assertEqual(result["status"], "failed")
        self.assertIn("already exists", str(result.get("message") or result.get("error") or result))
        self.assertEqual(FakeVCenterNode.destroyed_vms, [])
        self.assertEqual(FakeVCenterNode.destroyed_vm_requests, [])

    def _failed_creation_node(self, outcome: dict, asked: list):
        class FailedCreationNode(FakeVCenterNode):
            def create_vm_shell(self, **kwargs):  # type: ignore[override]
                error = RuntimeError(
                    f"Could not create VM '{kwargs['vm_name']}' with the disk controllers it was backed up with (PVSCSI 0): "
                    "vCenter task failed: A general system error occurred"
                )
                error.created_vm_name = kwargs["vm_name"]
                error.created_host_name = kwargs["host_name"]
                error.created_annotation = "Restored from backup on vc.local"
                raise error

            def remove_vm_left_by_failed_creation(self, failure):  # type: ignore[no-untyped-def]
                asked.append((failure.created_vm_name, failure.created_host_name))
                return dict(outcome)

        return FailedCreationNode

    def test_a_failed_creation_removes_the_vm_vcenter_made_after_all(self) -> None:
        asked: list = []
        updates: list = []

        result = self._run_demo_restore(self._failed_creation_node({"state": "removed", "moref": "vm-77"}, asked), updates.append)

        self.assertEqual(result["status"], "failed")
        self.assertIn("A general system error occurred", str(result))
        self.assertEqual(len(asked), 1)
        messages = [str(update.get("message") or "") for update in updates]
        self.assertTrue(any("created it on" in message and "that VM was removed" in message for message in messages), messages)
        self.assertFalse([update for update in updates if update.get("warning")])

    def test_a_failed_creation_whose_vm_cannot_go_warns_with_its_name(self) -> None:
        asked: list = []
        updates: list = []

        result = self._run_demo_restore(
            self._failed_creation_node({"state": "left", "moref": "vm-77", "problem": "InvalidState"}, asked), updates.append
        )

        self.assertEqual(result["status"], "failed")
        warnings = [update["warning"] for update in updates if update.get("warning")]
        self.assertEqual([warning["code"] for warning in warnings], ["restore_vm_left"])
        self.assertIn(asked[0][0], warnings[0]["message"])
        self.assertIn("remove it by hand", warnings[0]["message"])

    def test_a_failed_creation_with_no_vm_after_it_adds_nothing(self) -> None:
        asked: list = []
        updates: list = []

        result = self._run_demo_restore(self._failed_creation_node({"state": "none"}, asked), updates.append)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(asked), 1)
        self.assertFalse([update for update in updates if update.get("warning")])
        self.assertFalse([update for update in updates if "created it on" in str(update.get("message") or "")])

    def test_a_restore_without_the_moref_of_its_shell_destroys_nothing(self) -> None:
        class NoMorefNode(FakeVCenterNode):
            def create_vm_shell(self, **kwargs):  # type: ignore[override]
                payload = super().create_vm_shell(**kwargs)
                payload["vm_moref"] = ""
                payload["network_adapters"] = list(kwargs["config_metadata"]["network_adapters"])
                return payload

        def stop_once_the_vm_exists(payload: dict) -> None:
            if "Network adapter" in str(payload.get("message") or ""):
                raise TaskStopRequested("Session stop requested")

        result = self._run_demo_restore(NoMorefNode, stop_once_the_vm_exists)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(FakeVCenterNode.destroyed_vms, [])

    def test_a_stopped_restore_destroys_its_shell_by_the_moref_it_got_back(self) -> None:
        class ReportingNode(FakeVCenterNode):
            def create_vm_shell(self, **kwargs):  # type: ignore[override]
                payload = super().create_vm_shell(**kwargs)
                payload["network_adapters"] = list(kwargs["config_metadata"]["network_adapters"])
                return payload

        def stop_once_the_vm_exists(payload: dict) -> None:
            if "Network adapter" in str(payload.get("message") or ""):
                raise TaskStopRequested("Session stop requested")

        result = self._run_demo_restore(ReportingNode, stop_once_the_vm_exists)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(
            FakeVCenterNode.destroyed_vm_requests, [{"vm_name": "existing-vm", "vm_moref": "vm-restore-001"}]
        )

    def test_vcenter_vm_restore_sends_each_adapter_to_its_own_target_network(self) -> None:
        # Two adapters recorded on one source network name -- what a distributed
        # switch's port groups used to be recorded as. network_map, keyed by
        # that name, holds only the last target picked; the per-adapter map is
        # what keeps them apart.
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096},
            }
        }

        class ReportingNode(FakeVCenterNode):
            # Like the real node: an adapter whose network the host lacks is left out.
            def create_vm_shell(self, **kwargs):  # type: ignore[override]
                payload = super().create_vm_shell(**kwargs)
                payload["network_adapters"] = [
                    {**adapter, "attached": adapter.get("network") != "Lab"}
                    for adapter in kwargs["config_metadata"]["network_adapters"]
                ]
                return payload

        fake_module = types.SimpleNamespace(VCenterNode=ReportingNode)
        shared = "DVSwitch: 50 16 aa bb"

        with tempfile.TemporaryDirectory() as temp_dir:
            (pathlib.Path(temp_dir) / "01-demo-vm.vmdk").write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "firmware": "bios",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [
                                {"label": "Network adapter 1", "network": shared, "connected": True},
                                {"label": "Network adapter 2", "network": shared, "connected": True},
                                {"label": "Network adapter 3", "network": "Lab", "connected": True},
                            ],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-vm-nics", manifest_path)

            task = {
                "id": "task-vcenter-restore-nics",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-vm-nics",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                    "network_map": {shared: "Backup"},
                    "network_adapter_map": [
                        {"index": 0, "source_network": shared, "target_network": "Prod"},
                        {"index": 1, "source_network": shared, "target_network": "Backup"},
                    ],
                },
            }
            messages: list[str] = []

            def capture(update: dict[str, object]) -> None:
                messages.append(str(update.get("message") or ""))

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped",
                    side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok"),
                ):
                    result = run_task(task, progress_callback=capture)

        self.assertEqual(result["status"], "completed")
        adapters = ReportingNode.created_vms[0]["config_metadata"]["network_adapters"]
        self.assertEqual([adapter["network"] for adapter in adapters], ["Prod", "Backup", "Lab"])
        self.assertEqual([adapter.get("source_network") for adapter in adapters], [shared, shared, None])
        self.assertIn(f"Network adapter 1 restored on network Prod (mapped from source network {shared})", messages)
        self.assertIn(f"Network adapter 2 restored on network Backup (mapped from source network {shared})", messages)
        self.assertIn("Network adapter 3 was not restored: network Lab was not found on host esx-dst.local", messages)
        self.assertEqual(len(result["result"]["network_adapters"]), 3)

    @staticmethod
    def _disk_c_added_after_incremental_entry(
        index: int, task_root: "pathlib.Path", label: str, filename: str
    ) -> dict[str, object]:
        return {
            "index": index,
            "disk_label": label,
            "datastore_path": f"[datastore1] demo-vm/{filename}",
            "uuid": f"disk-uuid-{index}",
            "destination_path": "",
            "abr_path": str(task_root),
            "abr_backup_name": filename,
            "storage_mode": "local",
            "store_mode": "full",
            "source_disk_type_code": 5,
            "source_disk_type_name": "vmfs_flat",
        }

    def _write_disk_c_added_after_incremental_scenario(
        self, temp_dir: "pathlib.Path"
    ) -> tuple["pathlib.Path", "pathlib.Path", "pathlib.Path"]:
        def _vm_config() -> dict[str, object]:
            return {
                "guest_id": "ubuntu64Guest",
                "guest_os": "Ubuntu Linux (64-bit)",
                "num_cpu": 2,
                "memory_mb": 4096,
                "network_adapters": [],
            }

        entry = self._disk_c_added_after_incremental_entry

        full_v1_root = pathlib.Path(temp_dir) / "task-full-v1"
        full_v1_root.mkdir(parents=True, exist_ok=True)
        full_v1_manifest_path = full_v1_root / "manifest.json"
        full_v1_manifest_path.write_text(
            json.dumps(
                {
                    "backup_mode": "full",
                    "created_at": "2026-08-26T19:38:00+00:00",
                    "vm_name": "demo-vm",
                    "vm_config": _vm_config(),
                    "disks": [
                        entry(1, full_v1_root, "Hard disk 1", "01-demo-vm.vmdk"),
                        entry(2, full_v1_root, "Hard disk 2", "02-demo-vm.vmdk"),
                    ],
                }
            ),
            encoding="utf-8",
        )

        inc_v1_root = pathlib.Path(temp_dir) / "task-inc-v1"
        inc_v1_root.mkdir(parents=True, exist_ok=True)
        inc_v1_manifest_path = inc_v1_root / "manifest.json"
        inc_v1_disks = [
            entry(1, inc_v1_root, "Hard disk 1", "01-demo-vm.vmdk"),
            entry(2, inc_v1_root, "Hard disk 2", "02-demo-vm.vmdk"),
        ]
        for disk in inc_v1_disks:
            disk["store_mode"] = "incremental"
        inc_v1_manifest_path.write_text(
            json.dumps(
                {
                    "backup_mode": "incremental",
                    "created_at": "2026-08-26T19:38:30+00:00",
                    "vm_name": "demo-vm",
                    "vm_config": _vm_config(),
                    "disks": inc_v1_disks,
                }
            ),
            encoding="utf-8",
        )

        full_v2_root = pathlib.Path(temp_dir) / "task-full-v2"
        full_v2_root.mkdir(parents=True, exist_ok=True)
        full_v2_manifest_path = full_v2_root / "manifest.json"
        full_v2_manifest_path.write_text(
            json.dumps(
                {
                    "backup_mode": "full",
                    "created_at": "2026-08-26T19:40:00+00:00",
                    "vm_name": "demo-vm",
                    "vm_config": _vm_config(),
                    "disks": [
                        entry(1, full_v2_root, "Hard disk 1", "01-demo-vm.vmdk"),
                        entry(2, full_v2_root, "Hard disk 2", "02-demo-vm.vmdk"),
                        entry(3, full_v2_root, "Hard disk 3", "03-demo-vm.vmdk"),
                    ],
                }
            ),
            encoding="utf-8",
        )

        self._register_backup_point("point-full-v1", full_v1_manifest_path)
        self._register_backup_point(
            "point-inc-v1", inc_v1_manifest_path, parent_point_id="point-full-v1"
        )
        self._register_backup_point(
            "point-full-v2", full_v2_manifest_path, parent_point_id="point-inc-v1"
        )
        return full_v1_manifest_path, inc_v1_manifest_path, full_v2_manifest_path

    def test_vcenter_vm_restore_from_incremental_does_not_attach_disk_added_afterward(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            _, inc_v1_manifest_path, _ = self._write_disk_c_added_after_incremental_scenario(temp_dir)

            task = {
                "id": "task-vcenter-restore-inc-v1",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(inc_v1_manifest_path),
                    "point_id": "point-inc-v1",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(len(payload["disks"]), 2)

        disk_layout = FakeVCenterNode.created_vms[0]["disk_layout"]
        self.assertEqual(len(disk_layout), 2)
        restored_file_names = {entry.get("file_name") for entry in disk_layout}
        self.assertFalse(any("03-demo-vm" in name for name in restored_file_names))

        for command in recorded_commands:
            self.assertNotIn("03-demo-vm.vmdk", command)

        self.assertEqual(len(recorded_commands), 4)
        force_count = sum(1 for command in recorded_commands if "--force" in command)
        self.assertEqual(force_count, 2)

    def test_hostagent_vm_restore_from_incremental_does_not_attach_disk_added_afterward(self) -> None:
        FakeVCenterNode.service_type = "HostAgent"
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "esxi.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "root", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            _, inc_v1_manifest_path, _ = self._write_disk_c_added_after_incremental_scenario(temp_dir)

            task = {
                "id": "task-hostagent-restore-inc-v1",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(inc_v1_manifest_path),
                    "point_id": "point-inc-v1",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(len(payload["disks"]), 2)
        self.assertEqual(len(FakeVCenterNode.created_managed_disks), 2)
        for managed_disk in FakeVCenterNode.created_managed_disks:
            self.assertNotIn("03-demo-vm", str(managed_disk.get("disk_path") or ""))
        for command in recorded_commands:
            self.assertNotIn("03-demo-vm.vmdk", command)

    def test_vcenter_vm_restore_in_place_from_incremental_does_not_end_up_with_disk_added_afterward(self) -> None:
        self.original_vm["controllers"] = {"paravirtual:0": 1000}
        self.original_vm["disks"] = [
            {"slot": f"paravirtual:0:{unit}", "position": f"scsi:0:{unit}", "controller": "paravirtual:0", "controller_key": 1000, "unit_number": unit,
             "label": f"Hard disk {unit + 1}", "path": f"[datastore1] demo-vm/0{unit + 1}-demo-vm.vmdk",
             "base": f"[datastore1] demo-vm/0{unit + 1}-demo-vm.vmdk", "uuid": f"disk-uuid-{unit + 1}", "kind": "plain"}
            for unit in range(3)
        ]
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            _, inc_v1_manifest_path, _ = self._write_disk_c_added_after_incremental_scenario(temp_dir)

            task = {
                "id": "task-in-place-restore-inc-v1",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(inc_v1_manifest_path),
                    "point_id": "point-inc-v1",
                    "restore_mode": "in_place",
                    "target_vm_name": "demo-vm",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(len(payload["disks"]), 2)
        self.assertEqual(len(FakeVCenterNode.created_vms), 1)
        self.assertEqual(FakeVCenterNode.created_vms[0]["disk_layout"], [])
        created = [disk["disk_path"] for disk in FakeVCenterNode.created_managed_disks]
        self.assertEqual(created, ["[datastore1] demo-vm/01-demo-vm-rtask-in-.vmdk", "[datastore1] demo-vm/02-demo-vm-rtask-in-.vmdk"])
        self.assertEqual([attached["datastore_path"] for attached in FakeVCenterNode.attachments], created)
        self.assertEqual([(item["path"], item["uuid"]) for item in FakeVCenterNode.disk_uuids_set], list(zip(created, ["disk-uuid-1", "disk-uuid-2"], strict=True)))
        self.assertEqual(FakeVCenterNode.destroyed_vms, [])
        [plan] = self.switched_plans
        self.assertEqual([disk["old_path"] for disk in plan["disks"]], ["[datastore1] demo-vm/01-demo-vm.vmdk", "[datastore1] demo-vm/02-demo-vm.vmdk"])
        self.assertEqual(payload["kept_disks"], ["[datastore1] demo-vm/03-demo-vm.vmdk"])

    def _in_place_restore_task(
        self,
        temp_dir: "pathlib.Path",
        *,
        point_id: str,
        task_id: str,
        power_on: bool = False,
        vm_name: str = "demo-vm",
    ) -> dict[str, object]:
        manifest_path = pathlib.Path(temp_dir) / "manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "vm_name": vm_name,
                    "vm_config": {
                        "guest_id": "ubuntu64Guest",
                        "guest_os": "Ubuntu Linux (64-bit)",
                        "num_cpu": 2,
                        "memory_mb": 4096,
                        "network_adapters": [],
                    },
                    "disks": [
                        {
                            "index": 1,
                            "disk_label": "Hard disk 1",
                            "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                            "destination_path": "",
                            "abr_path": str(pathlib.Path(temp_dir)),
                            "abr_backup_name": "01-demo-vm.vmdk",
                            "storage_mode": "local",
                            "store_mode": "full",
                            "source_disk_type_code": 5,
                            "source_disk_type_name": "vmfs_flat",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self._register_backup_point(point_id, manifest_path)
        return {
            "id": task_id,
            "status": "queued",
            "task_type": "restore",
            "hypervisor_id": "hv-vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-uuid-1",
            "parameters": {
                "manifest_path": str(manifest_path),
                "point_id": point_id,
                "restore_mode": "in_place",
                # In-place restore always targets the source VM's own name —
                # engine/restore_start forces this server-side; here it's
                # set directly since the test drives run_task without going
                # through restore_start.
                "target_vm_name": vm_name,
                "target_host_name": "esx-dst.local",
                "target_datastore_name": "datastore2",
                "power_on": power_on,
                "tool_path": EXISTING_TOOL_PATH,
            },
        }

    def test_a_restored_disk_keeps_its_plain_name_when_there_is_room(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        self.assertEqual(vcenter_restore._build_disk_file_name(2, "demo-vm.vmdk"), "02-demo-vm.vmdk")

    def test_repeated_restores_cannot_grow_a_disk_name_past_the_limit(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        name = "demo-vm.vmdk"
        for _ in range(200):
            name = vcenter_restore._build_disk_file_name(1, name)

        self.assertLessEqual(len(name), vcenter_restore.RESTORED_DISK_FILE_NAME_LIMIT)
        self.assertTrue(name.startswith("01-"))
        self.assertTrue(name.endswith(".vmdk"))

    def test_a_restored_disk_still_leaves_room_for_a_snapshot_of_its_own(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        name = "d" * 104 + ".vmdk"
        for _ in range(10):
            name = vcenter_restore._build_disk_file_name(1, name)
            delta = f"{name[:-5]}-000001-sesparse.vmdk"
            self.assertLessEqual(
                len(delta),
                vcenter_restore.VSPHERE_DISK_FILE_NAME_LIMIT,
                "a restored disk that cannot be snapshotted can never be backed up again",
            )

    def test_disks_of_one_vm_stay_distinct_even_when_their_names_are_trimmed(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        source = f"{'q' * 400}.vmdk"
        names = {vcenter_restore._build_disk_file_name(index, source) for index in (1, 2, 3)}

        self.assertEqual(len(names), 3)
        for name in names:
            self.assertLessEqual(len(name), vcenter_restore.RESTORED_DISK_FILE_NAME_LIMIT)

    def test_a_staging_name_never_exceeds_what_vsphere_accepts(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        for length in (8, 60, 61, 62, 80, 125):
            staging = vcenter_restore._build_staging_vm_name("x" * length, "abcdef1234")
            self.assertLessEqual(len(staging), vcenter_restore.VSPHERE_VM_NAME_LIMIT, length)
            self.assertTrue(staging.endswith("-restoring-abcdef12"), length)

    def test_a_short_name_keeps_its_whole_staging_name(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        self.assertEqual(
            vcenter_restore._build_staging_vm_name("demo-vm", "abcdef1234"),
            "demo-vm-restoring-abcdef12",
        )

    def test_a_restored_disk_file_name_stays_within_the_datastore_limit(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        path = vcenter_restore._build_restore_target_path(
            f"[datastore1] vm/{'y' * 300}.vmdk", "abcdef1234"
        )
        file_name = path.rsplit("/", 1)[-1]

        self.assertLessEqual(len(file_name), vcenter_restore.RESTORED_DISK_FILE_NAME_LIMIT)
        self.assertTrue(file_name.endswith("-restored-abcdef12.vmdk"))

    def test_an_in_place_restore_works_for_a_name_that_leaves_no_room_for_the_suffix(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        long_name = "prod-eu-west-db-cluster-01-node-03-" + "x" * 27
        self.assertEqual(len(long_name), 62)
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": long_name,
                "payload": {},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = self._in_place_restore_task(
                temp_dir,
                point_id="point-ip-long",
                task_id="task-in-place-long-name",
                vm_name=long_name,
            )

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        staging_name = FakeVCenterNode.created_vms[0]["vm_name"]
        self.assertLessEqual(len(staging_name), vcenter_restore.VSPHERE_VM_NAME_LIMIT)
        self.assertNotEqual(staging_name, long_name)
        self.assertEqual(FakeVCenterNode.renamed_vms, [])
        self.assertEqual([(plan["name"], plan["staging_name"]) for plan in self.switched_plans], [(long_name, staging_name)])

    def test_an_in_place_restore_writes_the_disks_through_a_temporary_vm_and_switches_the_vm_to_them(self) -> None:
        result, updates = self._run_in_place_restore("task-in-place-swap")

        self.assertEqual(result["status"], "completed", result)
        payload = result["result"]
        self.assertEqual((payload["restore_mode"], payload["target_vm_name"], payload["target_vm_id"]), ("in-place", "demo-vm", "vm-104"))
        self.assertEqual(self.found_originals, [{"vm_id": "vm-uuid-1", "instance_uuid": "", "name": "demo-vm"}])
        [staging] = FakeVCenterNode.created_vms
        self.assertTrue(staging["vm_name"].startswith("demo-vm-restoring-"))
        self.assertEqual(staging["config_metadata"]["network_adapters"], [])
        self.assertEqual(staging["disk_layout"], [])
        self.assertEqual([disk["disk_path"] for disk in FakeVCenterNode.created_managed_disks], ["[datastore1] demo-vm/demo-vm-rtask-in-.vmdk"])
        self.assertEqual(
            [(attached["vm_name"], attached["datastore_path"]) for attached in FakeVCenterNode.attachments],
            [(staging["vm_name"], "[datastore1] demo-vm/demo-vm-rtask-in-.vmdk")],
        )
        [plan] = self.switched_plans
        self.assertEqual(
            (plan["vm_id"], plan["name"], plan["staging_name"], plan["staging_vm_id"], plan["was_powered_on"]),
            ("vm-104", "demo-vm", staging["vm_name"], "vm-restore-001", True),
        )
        self.assertEqual(
            [(disk["old_path"], disk["new_path"]) for disk in plan["disks"]],
            [("[datastore1] demo-vm/demo-vm.vmdk", "[datastore1] demo-vm/demo-vm-rtask-in-.vmdk")],
        )
        self.assertEqual((FakeVCenterNode.destroyed_vms, FakeVCenterNode.renamed_vms, FakeVCenterNode.powered_on_vms), ([], [], []))
        self.assertEqual(self.settled_configs, [{"vm_id": "vm-104", "name": "demo-vm", "point_id": "point-task-in-place-swap", "num_cpu": 2}])
        recorded = [update["swap_plan"] for update in updates if "swap_plan" in update]
        self.assertEqual([bool(item) for item in recorded], [True, True, False])
        self.assertTrue(recorded[1]["committed"])
        self.assertEqual(recorded[0]["guard_snapshot"], "abr-in-place-task-in-")
        self.assertEqual([update.get("staging_vm_id") for update in updates if update.get("staging_vm_id")], ["vm-restore-001"])

    def test_an_in_place_restore_keeps_the_vm_itself(self) -> None:
        result, _updates = self._run_in_place_restore("task-in-place-identity")

        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["result"]["identity_preserved"])
        self.assertTrue(result["result"]["placement_preserved"])
        self.assertEqual(FakeVCenterNode.renamed_vms, [])

    def _run_in_place_restore(self, task_id: str, progress=None, run=None) -> tuple[dict, list[dict]]:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096},
            }
        }
        updates: list[dict] = []
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        with tempfile.TemporaryDirectory() as temp_dir:
            (pathlib.Path(temp_dir) / "01-demo-vm.vmdk").write_text("fake-vmdk", encoding="utf-8")
            task = self._in_place_restore_task(temp_dir, point_id=f"point-{task_id}", task_id=task_id)
            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}),
                patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped",
                    side_effect=run or (lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok")),
                ),
            ):
                result = run_task(task, progress_callback=progress or updates.append)
        return result, updates

    def test_the_vm_is_set_back_to_the_points_configuration_and_what_it_keeps_is_named(self) -> None:
        self.config_result = (["2 vCPU (was 4)", "Network adapter 2 on Data removed: restore point p has no such adapter"], ["VM demo-vm keeps its efi firmware; restore point p has bios"])

        result, updates = self._run_in_place_restore("task-in-place-config")

        self.assertEqual(result["status"], "completed")
        messages = [update.get("message") for update in updates]
        self.assertIn(
            "demo-vm set back to restore point point-task-in-place-config: 2 vCPU (was 4); Network adapter 2 on Data removed: restore point p has no such adapter",
            messages,
        )
        [warning] = [update["warning"] for update in updates if (update.get("warning") or {}).get("code") == "in_place_config_kept"]
        self.assertEqual(warning["message"], "VM demo-vm keeps its efi firmware; restore point p has bios")

    def test_a_configuration_that_cannot_be_set_back_fails_the_restore_and_the_vm_goes_back(self) -> None:
        self.config_result = RuntimeError("Permission to perform this operation was denied.")

        result, updates = self._run_in_place_restore("task-in-place-config-fail")

        self.assertEqual(result["status"], "failed")
        self.assertIn("Permission to perform this operation was denied", result["result"]["message"])
        self.assertTrue(any("failed; it is back as it was" in str(update.get("message")) for update in updates))
        recorded = [update["swap_plan"] for update in updates if "swap_plan" in update]
        self.assertFalse(any(item.get("committed") for item in recorded if item))

    def test_a_disk_the_point_does_not_have_stays_attached_and_is_named(self) -> None:
        self.original_vm["disks"].append(
            {"slot": "paravirtual:0:1", "position": "scsi:0:1", "controller": "paravirtual:0", "controller_key": 1000, "unit_number": 1, "label": "Hard disk 2",
             "path": "[datastore1] demo-vm/demo-vm_1.vmdk", "base": "[datastore1] demo-vm/demo-vm_1.vmdk", "uuid": "", "kind": "plain"}
        )

        result, updates = self._run_in_place_restore("task-in-place-kept")

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["kept_disks"], ["[datastore1] demo-vm/demo-vm_1.vmdk"])
        [plan] = self.switched_plans
        self.assertEqual([disk["old_path"] for disk in plan["disks"]], ["[datastore1] demo-vm/demo-vm.vmdk"])
        [warning] = [update["warning"] for update in updates if (update.get("warning") or {}).get("code") == "in_place_disk_kept"]
        self.assertEqual(
            warning["message"],
            "Hard disk 2 of demo-vm ([datastore1] demo-vm/demo-vm_1.vmdk) is not in restore point point-task-in-place-kept; it stays attached as it is",
        )

    def test_a_vm_with_snapshots_is_restored_and_keeps_them(self) -> None:
        self.original_vm["snapshots"] = ["before-upgrade"]
        self.held_note = "VM demo-vm keeps its snapshot(s) before-upgrade, and they keep the disk(s) it had before the restore: [datastore1] demo-vm/demo-vm.vmdk"

        result, updates = self._run_in_place_restore("task-in-place-snapshots")

        self.assertEqual(result["status"], "completed")
        self.assertTrue(any("has snapshot(s) before-upgrade; they are kept" in str(update.get("message")) for update in updates))
        [plan] = self.switched_plans
        self.assertEqual((plan["guard_snapshot"], plan["old_bases"]), ("abr-in-place-task-in-", ["[datastore1] demo-vm/demo-vm.vmdk"]))
        [warning] = [update["warning"] for update in updates if (update.get("warning") or {}).get("code") == "in_place_snapshot_disks"]
        self.assertEqual(warning["message"], self.held_note)

    def test_an_earlier_interrupted_in_place_restore_of_the_vm_is_settled_first(self) -> None:
        TASKS["task-earlier"] = {
            "id": "task-earlier",
            "task_type": "restore",
            "status": "failed",
            "parameters": {"restore_mode": "in_place", "target_vm_name": "demo-vm"},
            "result": {"in_place_vm_id": "vm-uuid-1", "staging_vm_id": "vm-77", "swap_plan": {}},
            "logs": [],
        }
        self.addCleanup(TASKS.pop, "task-earlier", None)

        with patch(
            "python.srv.plugins.vcenter.vcenter_inplace.recover",
            return_value=("Removed the temporary VM demo-vm-restoring-taskearl", True, False),
        ) as recover:
            result, updates = self._run_in_place_restore("task-in-place-after")

        self.assertEqual(result["status"], "completed")
        recover.assert_called_once()
        self.assertEqual(recover.call_args.args[2], "demo-vm-restoring-task-ear")
        self.assertEqual((TASKS["task-earlier"]["result"]["staging_vm_id"], TASKS["task-earlier"]["result"]["swap_plan"]), ("", {}))
        self.assertIn("After the interruption: Removed the temporary VM demo-vm-restoring-taskearl", [line["message"] for line in TASKS["task-earlier"]["logs"]])
        self.assertIn(
            "An earlier in-place restore of demo-vm (session task-earlier) was interrupted: Removed the temporary VM demo-vm-restoring-taskearl",
            [update.get("message") for update in updates],
        )

    def test_a_stop_requested_once_the_disks_are_switched_does_not_break_the_finish(self) -> None:
        def stop_after_the_switch(update: dict) -> None:
            if "now uses the restored disks" in str(update.get("message")) or "set back to restore point" in str(update.get("message")):
                raise TaskStopRequested("Session stop requested")

        self.config_result = (["2 vCPU (was 4)"], [])
        result, _updates = self._run_in_place_restore("task-in-place-stop-late", progress=stop_after_the_switch)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.switched_plans), 1)

    def _run_soap_in_place_restore(self, task_id: str, **parameters) -> tuple[dict, list[dict], list[list[str]]]:
        commands: list[list[str]] = []
        original = self._in_place_restore_task

        def with_soap(temp_dir, point_id, task_id):
            task = original(temp_dir, point_id=point_id, task_id=task_id)
            task["parameters"].update({"vsphere_transport": "soap", **parameters})
            return task

        def record(command, **kwargs):
            commands.append(list(command))
            return FakeCompletedProcess(returncode=0, stdout="ok")

        updates: list[dict] = []
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {"host": "vc.local", "port": 443, "verify_ssl": False, "credentials": {"username": "administrator", "password": "secret"}},
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        with tempfile.TemporaryDirectory() as temp_dir:
            (pathlib.Path(temp_dir) / "01-demo-vm.vmdk").write_text("fake-vmdk", encoding="utf-8")
            task = with_soap(temp_dir, f"point-{task_id}", task_id)
            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}),
                patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=record),
            ):
                result = run_task(task, progress_callback=updates.append)
        return result, updates, commands

    def test_a_soap_restore_lets_the_tool_create_each_disk_and_moves_it_to_its_slot(self) -> None:
        result, updates, commands = self._run_soap_in_place_restore("task-soap-restore")

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["vsphere_transport"], "soap")
        self.assertIsNone(result["result"]["transport_mode"])
        [shell] = FakeVCenterNode.created_vms
        self.assertFalse(shell["create_disks"])
        [command] = [command for command in commands if "restore" in command]
        self.assertIn("--api", command)
        self.assertEqual(command[command.index("--api") + 1], "soap")
        self.assertEqual(command[command.index("--cluster") + 1], "Cluster-A")
        self.assertNotIn("--transport", command)
        self.assertEqual([disk["path"] for disk in FakeVCenterNode.adopted_disks], shell["disk_paths"])
        self.assertIn("Disk 1/1 attached to PVSCSI 0 unit 0", [update.get("message") for update in updates])
        self.assertIn("Disks are written over the vSphere SOAP API", [update.get("message") for update in updates])

    def test_a_soap_restore_keeps_disks_thin_and_says_so_when_thick_was_asked_for(self) -> None:
        result, updates, _commands = self._run_soap_in_place_restore("task-soap-thick", disk_type="thick")

        self.assertEqual(result["status"], "completed", result)
        [warning] = [update["warning"] for update in updates if (update.get("warning") or {}).get("code") == "soap_thin_disks"]
        self.assertEqual(warning["disks"], [1])
        self.assertIn("asked for thick provisioning and stay thin", warning["message"])

    def test_a_chain_that_cannot_go_to_the_tool_in_one_run_is_refused_over_soap(self) -> None:
        two_runs = [{"abr_path": "/a", "abr_backup_name": "full", "store_mode": "full", "source": "full"},
                    {"abr_path": "/b", "abr_backup_name": "inc", "store_mode": "incremental", "source": "inc"}]
        with patch("python.srv.plugins.vcenter.vcenter_restore._abr_restore_runs", return_value=two_runs):
            result, _updates, commands = self._run_soap_in_place_restore("task-soap-chain")

        self.assertEqual(result["status"], "failed")
        self.assertIn("cannot be restored over the vSphere SOAP API", result["result"]["message"])
        self.assertIn("Use the VDDK transport", result["result"]["message"])
        self.assertEqual([command for command in commands if "restore" in command], [])

    def test_a_vddk_restore_still_creates_the_disks_and_passes_its_transport(self) -> None:
        result, updates, commands = self._run_soap_in_place_restore("task-vddk-restore", vsphere_transport="vddk")

        self.assertEqual(result["status"], "completed", result)
        self.assertIn("Disks are written over VDDK", [update.get("message") for update in updates])
        [shell] = FakeVCenterNode.created_vms
        self.assertTrue(shell["create_disks"])
        [command] = [command for command in commands if "restore" in command]
        self.assertNotIn("--api", command)
        self.assertNotIn("--cluster", command)
        self.assertEqual(FakeVCenterNode.adopted_disks, [])

    def test_a_restore_to_a_new_name_leaves_identity_alone(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            (pathlib.Path(temp_dir) / "01-demo-vm.vmdk").write_text("fake-vmdk", encoding="utf-8")
            task = self._in_place_restore_task(temp_dir, point_id="point-new-name", task_id="task-new-name")
            task["parameters"]["restore_mode"] = "new_vm"
            task["parameters"]["target_vm_name"] = "demo-vm-copy"

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped",
                    side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok"),
                ):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual((self.found_originals, self.switched_plans, self.settled_configs), ([], [], []))
        self.assertEqual((FakeVCenterNode.destroyed_vms, FakeVCenterNode.renamed_vms), ([], []))
        self.assertFalse(result["result"]["identity_preserved"])

    def test_an_in_place_restore_powers_the_vm_on_when_asked(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {"host": "vc.local", "port": 443, "verify_ssl": False, "credentials": {"username": "administrator", "password": "secret"}},
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {"resource_type": "virtual_machine", "external_id": "vm-uuid-1", "name": "demo-vm", "payload": {}}
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            (pathlib.Path(temp_dir) / "01-demo-vm.vmdk").write_text("fake-vmdk", encoding="utf-8")
            task = self._in_place_restore_task(temp_dir, point_id="point-ip-2", task_id="task-in-place-power-on", power_on=True)
            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}),
                patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok")),
            ):
                result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.powered_on_vms, ["demo-vm"])
        self.assertEqual(len(self.switched_plans), 1)

    def test_vcenter_vm_restore_in_place_failure_before_swap_leaves_original_untouched(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            (pathlib.Path(temp_dir) / "01-demo-vm.vmdk").write_text("fake-vmdk", encoding="utf-8")
            task = self._in_place_restore_task(temp_dir, point_id="point-ip-3", task_id="task-in-place-fail-before-swap")

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=1, stdout="", stderr="disk write failed")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "failed")
        staging_name = FakeVCenterNode.created_vms[0]["vm_name"]
        self.assertTrue(staging_name.startswith("demo-vm-restoring-"))

        self.assertEqual(FakeVCenterNode.destroyed_vms, [staging_name])
        self.assertEqual(FakeVCenterNode.powered_off_vms, [])
        self.assertEqual(FakeVCenterNode.renamed_vms, [])
        self.assertEqual(self.switched_plans, [])
        self.assertEqual(FakeVCenterNode.deleted_managed_disks, ["[datastore1] demo-vm/demo-vm-rtask-in-.vmdk"])

    def test_a_failed_switch_fails_the_restore_and_leaves_the_cleanup_to_the_switch(self) -> None:
        self.switch_failure = RuntimeError("vCenter task failed: host disconnected")

        result, updates = self._run_in_place_restore("task-in-place-switch-fails")

        self.assertEqual(result["status"], "failed")
        self.assertIn("host disconnected", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.destroyed_vms, [])
        self.assertEqual(self.settled_configs, [])
        recorded = [update["swap_plan"] for update in updates if "swap_plan" in update]
        self.assertEqual([bool(item) for item in recorded], [True, False])

    new_vm_parameters: ClassVar[dict[str, object]] = {}

    def _run_new_vm_restore(
        self, task_id: str, progress_callback=None, *, power_on: bool = True, run=None
    ) -> dict[str, object]:
        self._register_vcenter_hypervisor()
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        with tempfile.TemporaryDirectory() as temp_dir:
            task = self._in_place_restore_task(temp_dir, point_id=f"point-{task_id}", task_id=task_id, power_on=power_on)
            del task["parameters"]["restore_mode"]
            task["parameters"].update(self.new_vm_parameters, target_vm_name="demo-vm-restored")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["vm_config"]["boot_order"] = [{"type": "cdrom"}]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}), patch(
                "python.srv.plugins.vcenter.vcenter_restore.run_capped",
                side_effect=run or (lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok")),
            ):
                return run_task(task, progress_callback=progress_callback)

    def _assert_restored_vm_kept(self, result, updates, code: str, message: str) -> None:
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(FakeVCenterNode.destroyed_vms, [])
        self.assertEqual(
            [update["warning"] for update in updates if update.get("warning")],
            [{"code": code, "message": message, "vm_name": "demo-vm-restored"}],
        )

    def test_a_restored_vm_that_does_not_start_is_kept_with_a_warning(self) -> None:
        updates: list[dict[str, object]] = []

        def refuse(node, vm_name: str, vm_moref: str | None = None) -> None:
            raise RuntimeError("vCenter task failed: Insufficient resources to satisfy configured failover level.")

        with patch.object(FakeVCenterNode, "power_on_vm", refuse):
            result = self._run_new_vm_restore("task-no-start", updates.append)

        self._assert_restored_vm_kept(
            result,
            updates,
            "power_on_failed",
            "demo-vm-restored is restored but did not start: vCenter task failed: "
            "Insufficient resources to satisfy configured failover level.",
        )
        self.assertIsNone(result["result"]["power_state"])

    def test_a_restored_vm_whose_boot_order_fails_is_kept_and_still_started(self) -> None:
        updates: list[dict[str, object]] = []

        def refuse(node, *args, **kwargs) -> None:
            raise RuntimeError("vCenter task failed: Invalid configuration for device")

        with patch.object(FakeVCenterNode, "apply_boot_order", refuse):
            result = self._run_new_vm_restore("task-no-boot-order", updates.append)

        self._assert_restored_vm_kept(
            result,
            updates,
            "boot_order_not_restored",
            "demo-vm-restored is restored but its boot order could not be set: "
            "vCenter task failed: Invalid configuration for device",
        )
        self.assertEqual(FakeVCenterNode.powered_on_vms, ["demo-vm-restored"])

    def test_every_restore_of_a_disk_is_watched_for_a_stalled_data_path(self) -> None:
        watched: list[object] = []

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            watched.append(kwargs.get("stall_seconds"))
            return FakeCompletedProcess(returncode=0, stdout="ok")

        self._run_new_vm_restore("task-watched", run=fake_run)
        self._run_stopped_disk_restore(fake_run)

        self.assertEqual(watched, [180, 180])

    def test_a_stalled_restore_fails_and_removes_its_vm(self) -> None:
        updates: list[dict[str, object]] = []

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            raise DataPathStalled(181.0)

        result = self._run_new_vm_restore("task-stalled", updates.append, run=fake_run)

        self.assertEqual(result["status"], "failed")
        self.assertIn("No data moved for 181s while restoring disk 1/1", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.destroyed_vms, ["demo-vm-restored"])
        self.assertFalse([update for update in updates if update.get("warning")])

    def _restore_whose_cleanup_fails(self, failure: Exception, run_failure: Exception, *, in_place: bool = False, disks_too: bool = False):
        updates: list[dict[str, object]] = []

        def progress(update: dict[str, object]) -> None:
            updates.append(update)
            if update.get("warning") and isinstance(run_failure, ProcessCancelled):
                raise TaskStopRequested("Session stop requested")

        def refuse(node, *args, **kwargs) -> None:
            raise failure

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            raise run_failure

        with (
            patch.object(FakeVCenterNode, "destroy_vm", refuse),
            patch.object(FakeVCenterNode, "delete_managed_disk", refuse if disks_too else FakeVCenterNode.delete_managed_disk),
        ):
            if in_place:
                result, _ = self._run_in_place_restore("task-cleanup-fails", progress, run=fake_run)
            else:
                result = self._run_new_vm_restore("task-cleanup-fails", progress, run=fake_run)
        return result, [update for update in updates if update.get("warning")]

    def test_a_stopped_restore_that_cannot_remove_its_vm_names_it(self) -> None:
        result, warned = self._restore_whose_cleanup_fails(
            TimeoutError("vc.local:443 did not answer within 30s"), ProcessCancelled("cancellation requested")
        )

        self.assertEqual((result["status"], result["result"]["message"]), ("stopped", "Session stop requested"))
        message = (
            f"VM demo-vm-restored the restore created on {FakeVCenterNode.created_vms[0]['host_name']} could not be removed "
            "(vc.local:443 did not answer within 30s); remove it by hand"
        )
        self.assertEqual(
            [update["warning"] for update in warned], [{"code": "restore_vm_left", "message": message, "vm_name": "demo-vm-restored"}]
        )
        self.assertEqual(warned[0]["message"], message)
        self.assertNotIn("progress", warned[0])

    def test_a_failed_restore_that_cannot_remove_its_vm_keeps_its_own_cause(self) -> None:
        from pyVmomi import vim

        reasons = {
            "the connection to vc.local failed: Connection refused": ConnectionRefusedError(111, "Connection refused"),
            "vCenter task failed: The operation is not allowed in the current state": RuntimeError(
                "vCenter task failed: The operation is not allowed in the current state"
            ),
            "Permission to perform this operation was denied.": vim.fault.NoPermission(msg="Permission to perform this operation was denied."),
            "TimeoutError": TimeoutError(),
        }
        for reason, failure in reasons.items():
            with self.subTest(reason=reason):
                result, warned = self._restore_whose_cleanup_fails(failure, DataPathStalled(181.0))

                self.assertEqual(result["status"], "failed")
                self.assertIn("No data moved for 181s while restoring disk 1/1", result["result"]["message"])
                self.assertEqual([update["warning"]["code"] for update in warned], ["restore_vm_left"])
                self.assertIn(f"could not be removed ({reason}); remove it by hand", warned[0]["message"])

    def test_an_in_place_restore_stays_stopped_when_nothing_of_it_can_be_removed(self) -> None:
        result, warned = self._restore_whose_cleanup_fails(
            OSError(22, "Invalid argument"), ProcessCancelled("cancellation requested"), in_place=True, disks_too=True
        )

        self.assertEqual((result["status"], result["result"]["message"]), ("stopped", "Session stop requested"))
        self.assertEqual([update["warning"]["code"] for update in warned], ["restore_vm_left", "in_place_cleanup_incomplete"])
        self.assertIn("VM demo-vm-restoring-", warned[0]["message"])
        self.assertIn("[datastore1] demo-vm/demo-vm-rtask-cle.vmdk could not be removed and may be left; delete them by hand", warned[1]["message"])

    def test_an_in_place_restore_that_deletes_its_disks_names_only_the_vm(self) -> None:
        result, warned = self._restore_whose_cleanup_fails(RuntimeError("busy"), DataPathStalled(181.0), in_place=True)

        self.assertEqual(result["status"], "failed")
        self.assertIn("No data moved for 181s", result["result"]["message"])
        self.assertEqual([update["warning"]["code"] for update in warned], ["restore_vm_left"])
        self.assertEqual(FakeVCenterNode.deleted_managed_disks, ["[datastore1] demo-vm/demo-vm-rtask-cle.vmdk"])

    def test_a_replica_that_cannot_be_removed_is_left_to_the_replication_job(self) -> None:
        with patch.dict(self.new_vm_parameters, {"replica_marker": "marker of the job"}):
            result, warned = self._restore_whose_cleanup_fails(TimeoutError("no answer"), DataPathStalled(181.0))

        self.assertEqual(result["status"], "failed")
        self.assertIn("could not be removed (no answer); the next attempt or run of the replication job removes it", warned[0]["message"])
        self.assertNotIn("by hand", warned[0]["message"])

    def test_disks_after_the_one_that_lost_the_host_are_named_without_more_waits(self) -> None:
        from python.srv.plugins.vcenter import vcenter_restore

        asked: list[str] = []
        updates: list[dict[str, object]] = []

        class LostHost:
            host = "vc.local"

            def delete_managed_disk(self, path: str) -> None:
                asked.append(path)
                if path != "[ds] a.vmdk":
                    raise TimeoutError("vc.local:443 did not answer within 30s")

        vcenter_restore._remove_new_disks(LostHost(), "demo-vm", ["[ds] a.vmdk", "[ds] b.vmdk", "[ds] c.vmdk"], updates.append)

        self.assertEqual(asked, ["[ds] a.vmdk", "[ds] b.vmdk"])
        self.assertIn("disk file(s) [ds] b.vmdk, [ds] c.vmdk could not", updates[0]["warning"]["message"])

    def test_a_point_without_data_for_a_disk_is_refused_before_anything_is_created(self) -> None:
        with patch("python.srv.plugins.vcenter.vcenter_restore._resolve_abr_restore_layers", return_value=[]):
            vm_result = self._run_new_vm_restore("task-no-layers")
            disk_result = self._run_stopped_disk_restore(lambda command, **kwargs: FakeCompletedProcess(returncode=0))

        for result in (vm_result, disk_result):
            self.assertEqual(result["status"], "failed")
            self.assertIn("No .abr restore layers resolved for disk", result["result"]["message"])
        self.assertEqual((FakeVCenterNode.created_vms, FakeVCenterNode.created_managed_disks), ([], []))

    def _chain_restore_task(self, folder: pathlib.Path, task_id: str, *, in_place: bool = False) -> dict[str, object]:
        task = self._in_place_restore_task(str(folder), point_id="chain-1", task_id=task_id)
        written = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        for number in range(1, 6):
            session = folder / f"session-{number}"
            session.mkdir()
            disks = [
                {
                    **written["disks"][0],
                    "index": index,
                    "uuid": f"disk-uuid-{index}",
                    "disk_label": f"Hard disk {index}",
                    "datastore_path": f"[datastore1] demo-vm/demo-vm_{index}.vmdk",
                    "abr_path": str(session),
                    "abr_backup_name": f"0{index}-demo-vm.vmdk",
                    "controller_type": "paravirtual",
                    "controller_bus": 0,
                    "unit_number": index - 1,
                    "store_mode": "full" if number == 1 or (number, index) == (3, 3) else "incremental",
                }
                for index in range(1, 4)
            ]
            (session / "manifest.json").write_text(json.dumps({**written, "disks": disks}), encoding="utf-8")
            self._register_backup_point(
                f"chain-{number}", session / "manifest.json", parent_point_id=f"chain-{number - 1}" if number > 1 else None
            )
        task["parameters"].update(point_id="chain-5", manifest_path=str(folder / "session-5" / "manifest.json"))
        if not in_place:
            del task["parameters"]["restore_mode"]
            task["parameters"]["target_vm_name"] = "demo-vm-restored"
        return task

    def _run_counting_manifest_reads(self, task: dict[str, object]) -> tuple[dict[str, object], list[str]]:
        from python.srv.services import session_manifests

        read: list[str] = []
        original = session_manifests.restore_manifest

        def counted(point: dict[str, object], **kwargs) -> dict[str, object]:
            read.append(str(point["id"]))
            return original(point, **kwargs)

        with (
            patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": types.SimpleNamespace(VCenterNode=FakeVCenterNode)}),
            patch(
                "python.srv.plugins.vcenter.vcenter_restore.run_capped",
                side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok"),
            ),
            patch.object(session_manifests, "restore_manifest", counted),
        ):
            return run_task(task), sorted(read)

    def test_a_vm_restore_reads_each_manifest_of_its_chain_once(self) -> None:
        self._register_vcenter_hypervisor()
        with tempfile.TemporaryDirectory() as temp_dir:
            result, read = self._run_counting_manifest_reads(self._chain_restore_task(pathlib.Path(temp_dir), "task-chain"))

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(
            [[layer["point_id"] for layer in disk["restore_layers"]] for disk in result["result"]["disks"]],
            [[f"chain-{number}" for number in range(1, 6)]] * 2 + [[f"chain-{number}" for number in range(3, 6)]],
        )
        self.assertEqual(read, [f"chain-{number}" for number in range(1, 6)])

    def test_an_in_place_restore_reads_each_manifest_of_its_chain_once(self) -> None:
        self._register_vcenter_hypervisor()
        with tempfile.TemporaryDirectory() as temp_dir:
            result, read = self._run_counting_manifest_reads(
                self._chain_restore_task(pathlib.Path(temp_dir), "task-chain-in-place", in_place=True)
            )

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(read, [f"chain-{number}" for number in range(1, 6)])

    def test_a_disk_restore_reads_each_manifest_of_its_chain_once(self) -> None:
        self._register_vcenter_hypervisor()
        RESOURCES_BY_HV["hv-vc"][("disk", "vm-uuid-1-disk-3")] = {
            "resource_type": "disk",
            "external_id": "vm-uuid-1-disk-3",
            "name": "Hard disk 3",
            "payload": {"vm_id": "vm-uuid-1", "datastore_path": "[datastore1] demo-vm/demo-vm_3.vmdk", "uuid": "disk-uuid-3"},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            task = self._chain_restore_task(pathlib.Path(temp_dir), "task-chain-disk")
            task.update(resource_type="disk", resource_external_id="vm-uuid-1-disk-3")
            result, read = self._run_counting_manifest_reads(task)

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([layer["point_id"] for layer in result["result"]["restore_layers"]], ["chain-3", "chain-4", "chain-5"])
        self.assertEqual(read, [f"chain-{number}" for number in range(1, 6)])

    def test_a_manifest_named_outright_does_not_stand_in_for_the_one_of_the_restore_point(self) -> None:
        self._register_vcenter_hypervisor()
        with tempfile.TemporaryDirectory() as temp_dir:
            task = self._chain_restore_task(pathlib.Path(temp_dir), "task-chain-other-path")
            moved = pathlib.Path(temp_dir) / "moved.json"
            shutil.copy(str(task["parameters"]["manifest_path"]), moved)
            task["parameters"]["manifest_path"] = str(moved)
            result, read = self._run_counting_manifest_reads(task)

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(read, [*(f"chain-{number}" for number in range(1, 6)), "chain-5"])

    def test_a_chain_with_an_unreadable_manifest_is_refused_before_a_vm_is_created(self) -> None:
        self._register_vcenter_hypervisor()
        with tempfile.TemporaryDirectory() as temp_dir:
            task = self._chain_restore_task(pathlib.Path(temp_dir), "task-chain-unreadable")
            (pathlib.Path(temp_dir) / "session-2" / "manifest.json").unlink()
            result, _read = self._run_counting_manifest_reads(task)

        self.assertEqual(result["status"], "failed")
        self.assertIn("The manifest of restore point chain-2 cannot be read", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.created_vms, [])

    def test_a_stop_after_the_last_disk_keeps_the_vm_and_does_not_start_it(self) -> None:
        TASKS["task-late-restore-stop"] = {"id": "task-late-restore-stop"}
        self.addCleanup(TASKS.clear)
        updates: list[dict[str, object]] = []

        def stop_at_the_boot_order(update: dict[str, object]) -> None:
            updates.append(update)
            if str(update.get("message") or "").startswith("Boot order restored"):
                TASKS["task-late-restore-stop"]["cancel_requested"] = True
                raise TaskStopRequested("Session stop requested")

        result = self._run_new_vm_restore("task-late-restore-stop", stop_at_the_boot_order)

        self._assert_restored_vm_kept(
            result,
            updates,
            "stopped_after_completion",
            "Stop requested after every disk of demo-vm-restored was written: the VM was kept and not powered on",
        )
        self.assertEqual(FakeVCenterNode.powered_on_vms, [])

    def test_vcenter_vm_restore_accepts_differential_manifest(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            full_task_root = pathlib.Path(temp_dir) / "task-full"
            full_task_root.mkdir(parents=True, exist_ok=True)
            full_manifest_path = full_task_root / "manifest.json"
            full_manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "full",
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "guest_os": "Ubuntu Linux (64-bit)",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(full_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            diff_task_root = pathlib.Path(temp_dir) / "task-diff"
            diff_task_root.mkdir(parents=True, exist_ok=True)
            manifest_path = diff_task_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "differential",
                        "differential": True,
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "guest_os": "Ubuntu Linux (64-bit)",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(diff_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "incremental",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-full", full_manifest_path)
            self._register_backup_point(
                "point-diff", manifest_path, parent_point_id="point-full"
            )

            task = {
                "id": "task-vcenter-restore-differential-vm",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-diff",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        payload = result["result"]
        self.assertEqual(payload["restore_mode"], "new-vm")
        self.assertEqual(payload["disks"][0]["backup_mode"], "differential")
        # The differential chain replays full first, then the differential layer.
        self.assertEqual(len(recorded_commands), 2)
        for command in recorded_commands:
            self.assertEqual(command[1], "restore")
            self._assert_abr_mode_file(command)

    def test_vcenter_vm_restore_progress_does_not_regress_across_abr_layers(self) -> None:
        # Regression test: a disk with a multi-layer .abr chain (full +
        # incremental) restores as two sequential subprocess runs, each
        # reporting its own independent 0-100%. Before the fix, both layers
        # were mapped onto the *same* progress band, so the reported overall
        # progress snapped back down every time one layer finished and the
        # next began — visible on the Activity page as the bar rolling
        # backward mid-restore.
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            full_task_root = pathlib.Path(temp_dir) / "task-full"
            full_task_root.mkdir(parents=True, exist_ok=True)
            full_manifest_path = full_task_root / "manifest.json"
            full_manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "full",
                        "vm_name": "demo-vm",
                        "vm_config": {"guest_id": "ubuntu64Guest", "num_cpu": 2, "memory_mb": 4096, "network_adapters": []},
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(full_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            diff_task_root = pathlib.Path(temp_dir) / "task-diff"
            diff_task_root.mkdir(parents=True, exist_ok=True)
            manifest_path = diff_task_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "differential",
                        "differential": True,
                        "vm_name": "demo-vm",
                        "vm_config": {"guest_id": "ubuntu64Guest", "num_cpu": 2, "memory_mb": 4096, "network_adapters": []},
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(diff_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "incremental",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-full-prog", full_manifest_path)
            self._register_backup_point("point-diff-prog", manifest_path, parent_point_id="point-full-prog")

            task = {
                "id": "task-vcenter-restore-progress",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-diff-prog",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            progress_events: list[int] = []

            def capture(update: dict[str, object]) -> None:
                if update.get("stage") == "transfer" and isinstance(update.get("progress"), int):
                    progress_events.append(int(update["progress"]))

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                # Each layer's subprocess reports its own independent 0-100%
                # run, exactly like the real abr-vmdk-tool does per invocation.
                on_progress = kwargs.get("on_progress")
                if on_progress:
                    on_progress(0, 0)
                    on_progress(50, 1)
                    on_progress(100, 2)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task, progress_callback=capture)

        self.assertEqual(result["status"], "completed")
        # Two layers x (start-of-disk sample + 3 on_progress samples each).
        self.assertGreaterEqual(len(progress_events), 6)
        for earlier, later in zip(progress_events, progress_events[1:]):
            self.assertLessEqual(earlier, later, f"progress regressed somewhere in {progress_events}")

    def _two_layer_restore_counters(self, sizes: list[dict[str, int]]) -> tuple[dict, list[int]]:
        self._register_vcenter_hypervisor()
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        sent: list[int] = []

        def keep(update: dict) -> None:
            if update.get("stage") == "transfer" and update.get("transferred_bytes") is not None:
                sent.append(int(update["transferred_bytes"]))

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            kwargs["on_progress"](50, 0)
            kwargs["on_progress"](100, 0)
            return FakeCompletedProcess(returncode=0, stdout="ok")

        with tempfile.TemporaryDirectory() as temp_dir:
            manifests = []
            for name, mode, layer_sizes in zip(("full", "diff"), ("full", "incremental"), sizes):
                root = pathlib.Path(temp_dir) / name
                root.mkdir()
                manifest = root / "manifest.json"
                disk = {
                    "index": 1,
                    "disk_label": "Hard disk 1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "destination_path": "",
                    "abr_path": str(root),
                    "abr_backup_name": "01-demo-vm.vmdk",
                    "storage_mode": "local",
                    "store_mode": mode,
                    "source_disk_type_code": 5,
                    "source_disk_type_name": "vmfs_flat",
                    "capacity_gb": 16,
                    **layer_sizes,
                }
                manifest.write_text(
                    json.dumps(
                        {
                            "backup_mode": "full" if mode == "full" else "differential",
                            "vm_name": "demo-vm",
                            "vm_config": {"guest_id": "ubuntu64Guest", "num_cpu": 2, "memory_mb": 4096, "network_adapters": []},
                            "disks": [disk],
                        }
                    ),
                    encoding="utf-8",
                )
                manifests.append(manifest)
            self._register_backup_point("point-full-sizes", manifests[0])
            self._register_backup_point("point-diff-sizes", manifests[1], parent_point_id="point-full-sizes")
            task = {
                "id": "task-vcenter-restore-sizes",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifests[1]),
                    "point_id": "point-diff-sizes",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }
            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": types.SimpleNamespace(VCenterNode=FakeVCenterNode)}),
                patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run),
            ):
                result = run_task(task, progress_callback=keep)
        return result, sent

    def test_vcenter_restore_counts_the_data_its_layers_hold_rather_than_the_disk_capacity(self) -> None:
        mib = 1024**2
        result, sent = self._two_layer_restore_counters(
            [{"logical_bytes": 256 * mib, "stored_bytes": 90 * mib}, {"logical_bytes": 16 * mib, "stored_bytes": 4 * mib}]
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["transferred_bytes"], 272 * mib)
        self.assertTrue(sent)
        self.assertLessEqual(max(sent), 272 * mib)

    def test_vcenter_restore_from_points_without_recorded_sizes_counts_the_disk_capacity(self) -> None:
        result, _sent = self._two_layer_restore_counters([{}, {"logical_bytes": 16 * 1024**2}])

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["transferred_bytes"], 16 * 1024**3)

    def test_vcenter_vm_restore_defaults_host_and_datastore_from_manifest(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "guest_os": "Ubuntu Linux (64-bit)",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "source_host": "esx-src.local",
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[ds-01] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-defaults", manifest_path)

            task = {
                "id": "task-vcenter-restore-vm-defaults",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-defaults",
                    "target_vm_name": "demo-vm-restored",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        payload = result["result"]
        self.assertEqual(payload["target_host_name"], "esx-src.local")
        self.assertEqual(payload["target_datastore_name"], "ds-01")
        self.assertEqual(FakeVCenterNode.created_vms[0]["host_name"], "esx-src.local")
        self.assertEqual(FakeVCenterNode.created_vms[0]["datastore_name"], "ds-01")
        self.assertEqual(recorded_commands[0][1], "restore")
        self.assertIn("[ds-01] demo-vm-restored/01-demo-vm.vmdk", recorded_commands[0][recorded_commands[0].index("--vmdk") + 1])

    def test_vcenter_vm_restore_falls_back_to_bios_when_manifest_firmware_is_missing(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "guest_os": "Ubuntu Linux (64-bit)",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[ds-01] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-firmware", manifest_path)

            task = {
                "id": "task-vcenter-restore-vm-missing-firmware",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-firmware",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "ds-01",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    with self.assertLogs("python.srv.plugins.vcenter.vcenter_restore", level="WARNING") as logs:
                        result = run_task(task)

        payload = result["result"]
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(payload["source_firmware"])
        self.assertEqual(payload["requested_firmware"], "bios")
        self.assertEqual(payload["restored_firmware"], "bios")
        self.assertEqual(FakeVCenterNode.created_vms[0]["config_metadata"]["firmware"], "bios")
        self.assertTrue(
            any(
                "Source firmware is missing from restore point metadata; falling back to default firmware 'bios'."
                in message
                for message in logs.output
            )
        )
        self.assertIn("[ds-01] demo-vm-restored/01-demo-vm.vmdk", recorded_commands[0][recorded_commands[0].index("--vmdk") + 1])

    def test_restore_disk_can_resolve_backup_path_from_manifest(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1-disk-uuid-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                },
            },
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            full_task_root = pathlib.Path(temp_dir) / "task-full"
            full_task_root.mkdir(parents=True, exist_ok=True)
            full_manifest_path = full_task_root / "manifest.json"
            full_manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "full",
                        "vm_name": "demo-vm",
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "destination_path": "",
                                "abr_path": str(full_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            inc_task_root = pathlib.Path(temp_dir) / "task-inc"
            inc_task_root.mkdir(parents=True, exist_ok=True)
            manifest_path = inc_task_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "incremental",
                        "incremental": True,
                        "vm_name": "demo-vm",
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "destination_path": "",
                                "abr_path": str(inc_task_root),
                                "abr_backup_name": "01-demo-vm-inc.vmdk",
                                "storage_mode": "local",
                                "store_mode": "incremental",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-disk-full", full_manifest_path)
            self._register_backup_point(
                "point-disk-inc", manifest_path, parent_point_id="point-disk-full"
            )

            task = {
                "id": "task-vcenter-restore-disk-from-manifest",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "disk",
                "resource_external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-disk-inc",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        payload = result["result"]
        self.assertEqual(payload["manifest_path"], str(manifest_path.resolve()))
        # The selected restore point is the tip of the chain (the incremental
        # layer), so source_backup_path points at its .abr artifact.
        self.assertEqual(
            payload["source_backup_path"],
            f"{inc_task_root}/01-demo-vm-inc.vmdk",
        )
        # The chain replays full first, then the incremental layer.
        self.assertEqual(len(recorded_commands), 2)
        for command in recorded_commands:
            self.assertEqual(command[1], "restore")
            self._assert_abr_mode_file(command)
        self.assertEqual(recorded_commands[0][recorded_commands[0].index("--name") + 1], "01-demo-vm.vmdk")
        self.assertEqual(recorded_commands[1][recorded_commands[1].index("--name") + 1], "01-demo-vm-inc.vmdk")

    def test_restore_disk_forwards_encryption_key_to_abr_restore_command(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1-disk-uuid-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                },
            },
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []
        recorded_stdin: list[str | None] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            full_task_root = pathlib.Path(temp_dir) / "task-full"
            full_task_root.mkdir(parents=True, exist_ok=True)
            manifest_path = full_task_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "full",
                        "vm_name": "demo-vm",
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "destination_path": "",
                                "abr_path": str(full_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-disk-encrypted", manifest_path)

            task = {
                "id": "task-vcenter-restore-disk-encrypted",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "disk",
                "resource_external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-disk-encrypted",
                    "encryption_key": "hunter2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                recorded_stdin.append(kwargs.get("stdin_text"))
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    run_task(task)

        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertNotIn("--key", command)
        self.assertNotIn("hunter2", " ".join(command))
        self.assertIn("--stdin-keys", command)
        self.assertIn("key=hunter2\n", recorded_stdin[0])

    def _restore_disk_chain(self, *, chains: bool) -> tuple[list[list[str]], str]:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1-disk-uuid-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                },
            },
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            full_task_root = pathlib.Path(temp_dir) / "task-full"
            full_task_root.mkdir(parents=True, exist_ok=True)
            full_manifest_path = full_task_root / "manifest.json"
            full_manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "full",
                        "vm_name": "demo-vm",
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "destination_path": "",
                                "abr_path": str(full_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            inc_task_root = pathlib.Path(temp_dir) / "task-inc"
            inc_task_root.mkdir(parents=True, exist_ok=True)
            manifest_path = inc_task_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "incremental",
                        "incremental": True,
                        "vm_name": "demo-vm",
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "destination_path": "",
                                "abr_path": str(inc_task_root),
                                "abr_backup_name": "01-demo-vm-inc.vmdk",
                                "storage_mode": "local",
                                "store_mode": "incremental",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-strip-full", full_manifest_path)
            self._register_backup_point(
                "point-strip-inc", manifest_path, parent_point_id="point-strip-full"
            )

            task = {
                "id": "task-vcenter-restore-disk-chain",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "disk",
                "resource_external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-strip-inc",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run), patch(
                    "python.srv.plugins.vcenter.vcenter_restore.disk_tool_restores_chains", return_value=chains
                ):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        return recorded_commands, temp_dir

    def test_restore_disk_replays_full_then_incremental_abr_layers(self) -> None:
        recorded_commands, _temp_dir = self._restore_disk_chain(chains=False)
        # The incremental chain replays the full layer first, then the
        # incremental layer, each via a single restore command onto the
        # same restore target.
        self.assertEqual(len(recorded_commands), 2)
        for command in recorded_commands:
            self.assertEqual(command[1], "restore")
            self._assert_abr_mode_file(command)
        self.assertEqual(
            recorded_commands[0][recorded_commands[0].index("--name") + 1],
            "01-demo-vm.vmdk",
        )
        self.assertEqual(
            recorded_commands[1][recorded_commands[1].index("--name") + 1],
            "01-demo-vm-inc.vmdk",
        )
        self.assertEqual(recorded_commands[0][recorded_commands[0].index("--vmdk") + 1], recorded_commands[1][recorded_commands[1].index("--vmdk") + 1])

    def test_restore_disk_applies_a_chain_in_one_run_when_the_tool_takes_a_list(self) -> None:
        recorded_commands, temp_dir = self._restore_disk_chain(chains=True)

        self.assertEqual(len(recorded_commands), 1)
        command = recorded_commands[0]
        self.assertEqual(command[1], "restore")
        self.assertNotIn("--name", command)
        self.assertNotIn("--force", command)
        self.assertEqual(
            command[command.index("--source-names") + 1], "task-full/01-demo-vm.vmdk,task-inc/01-demo-vm-inc.vmdk"
        )
        self.assertEqual(command[command.index("--folder") + 1], str(pathlib.Path(temp_dir)))

    def test_vm_restore_rejects_query_only_backup_manifest(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "incremental",
                        "incremental": True,
                        "query_changed_areas_only": True,
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "storage_mode": "local",
                                "query_changed_areas_only": True,
                                "store_mode": "query-only",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-query-only", manifest_path)

            task = {
                "id": "task-vcenter-restore-query-only",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-query-only",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                result = run_task(task)

        self.assertEqual(result["status"], "failed")
        # A query-only / metadata-only restore point carries no replayable .abr
        # data and must be rejected by the chain resolver.
        self.assertIn("only contains metadata", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.created_vms, [])

    def test_vcenter_vm_restore_supports_per_disk_type_overrides(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path1 = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path2 = pathlib.Path(temp_dir) / "02-demo-vm.vmdk"
            backup_path1.write_text("fake-vmdk-1", encoding="utf-8")
            backup_path2.write_text("fake-vmdk-2", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/disk-1.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            },
                            {
                                "index": 2,
                                "disk_label": "Hard disk 2",
                                "datastore_path": "[datastore1] demo-vm/disk-2.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "02-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-overrides", manifest_path)

            task = {
                "id": "task-vcenter-restore-vm-overrides",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-overrides",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "disk_type": "original",
                    "disk_types": {"2": "thin-provisioned"},
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        payload = result["result"]
        self.assertEqual(payload["disk_count"], 2)
        self.assertEqual(payload["disks"][0]["requested_disk_type"], "original")
        self.assertEqual(payload["disks"][0]["resolved_disk_type_code"], int(VddkDiskType.VMFS_THIN))
        self.assertEqual(payload["disks"][1]["requested_disk_type"], int(VddkDiskType.VMFS_THIN))
        self.assertEqual(payload["disks"][1]["resolved_disk_type_code"], int(VddkDiskType.VMFS_THIN))
        # One .abr restore command per disk, replaying its full layer.
        self.assertEqual(len(recorded_commands), 2)
        self.assertEqual(recorded_commands[0][recorded_commands[0].index("--name") + 1], "01-demo-vm.vmdk")
        self.assertEqual(recorded_commands[1][recorded_commands[1].index("--name") + 1], "02-demo-vm.vmdk")
        for command in recorded_commands:
            self._assert_abr_mode_file(command)

    def test_hostagent_vm_restore_uses_precreated_vm_disks(self) -> None:
        FakeVCenterNode.service_type = "HostAgent"
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "esxi.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "root", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "debian12_64Guest",
                            "num_cpu": 2,
                            "memory_mb": 2048,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "capacity_gb": 20,
                                "datastore_path": "[ds-01] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-hostagent", manifest_path)

            task = {
                "id": "task-hostagent-restore-vm",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-hostagent",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-01.local",
                    "target_datastore_name": "ds-01",
                    "disk_type": "thick-provisioned",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        payload = result["result"]
        self.assertEqual(payload["service_type"], "HostAgent")
        self.assertEqual(payload["restore_mode"], "new-vm")
        self.assertEqual(payload["disk_type"], "thick-provisioned")
        self.assertEqual(FakeVCenterNode.created_vms[0]["disk_layout"], [])
        self.assertEqual(len(FakeVCenterNode.created_managed_disks), 1)
        self.assertEqual(len(FakeVCenterNode.attachments), 1)
        self.assertEqual(FakeVCenterNode.created_managed_disks[0]["disk_type_code"], 5)
        self.assertEqual(
            FakeVCenterNode.created_managed_disks[0]["disk_path"],
            "[ds-01] demo-vm-restored/01-demo-vm.vmdk",
        )
        self.assertEqual(recorded_commands[0][1], "restore")
        self.assertIn("[ds-01] demo-vm-restored/01-demo-vm.vmdk", recorded_commands[0])

    def test_a_backup_records_the_controller_and_slot_the_live_disk_is_on(self) -> None:
        FakeVCenterNode.live_disk_placement = {"controller_type": "sata", "controller_bus": 0, "unit_number": 5}
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "capacity_gb": 40,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "controller_type": "paravirtual",
                    "controller_bus": 0,
                    "unit_number": 0,
                },
            },
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-placement",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }
            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}),
                patch(
                    "python.srv.plugins.vcenter.vcenter_backup.run_capped",
                    return_value=FakeCompletedProcess(returncode=0, stdout="ok"),
                ),
            ):
                result = run_task(task)
            manifest_payload = _written_manifest(result)

        self.assertEqual(result["status"], "completed")
        disk = manifest_payload["disks"][0]
        self.assertEqual(
            (disk["controller_type"], disk["controller_bus"], disk["unit_number"]),
            ("sata", 0, 5),
        )

    def test_a_vm_restore_hands_each_disk_its_recorded_controller_and_slot(self) -> None:
        placements = [
            {"controller_type": "paravirtual", "controller_bus": 0, "unit_number": 3},
            {"controller_type": "sata", "controller_bus": 0, "unit_number": 5},
        ]
        for service_type in ("VirtualCenter", "HostAgent"):
            with self.subTest(service_type=service_type):
                FakeVCenterNode.service_type = service_type
                FakeVCenterNode.created_vms.clear()
                FakeVCenterNode.attachments.clear()
                FakeVCenterNode.created_managed_disks.clear()
                result, progress = self._restore_two_disks(placements)

                self.assertEqual(result["status"], "completed")
                shell = FakeVCenterNode.created_vms[0]
                self.assertEqual(
                    shell["disk_placements"],
                    [
                        {"label": "Hard disk 1", **placements[0]},
                        {"label": "Hard disk 2", **placements[1]},
                    ],
                )
                messages = [str(update.get("message")) for update in progress]
                self.assertIn("Hard disk 1 placed on PVSCSI 0:3, as it was backed up", messages)
                self.assertIn("Hard disk 2 placed on SATA 0:5, as it was backed up", messages)
                if service_type == "HostAgent":
                    self.assertEqual(
                        [attachment["placement"] for attachment in FakeVCenterNode.attachments],
                        shell["disk_placements"],
                    )

    def test_a_vm_restore_from_a_point_without_placements_keeps_the_old_layout_and_says_so(self) -> None:
        result, progress = self._restore_two_disks([{}, {}])

        self.assertEqual(result["status"], "completed")
        self.assertIsNone(FakeVCenterNode.created_vms[0]["disk_placements"])
        self.assertTrue(
            any(
                "does not record which controller and slot each disk was on" in str(update.get("message"))
                for update in progress
            )
        )

    def test_a_vm_restore_rebuilds_the_source_boot_order_and_says_what_it_could_not(self) -> None:
        boot_order = [
            {"type": "disk", "label": "Hard disk 1", "controller_type": "paravirtual", "controller_bus": 0, "unit_number": 0},
            {"type": "cdrom"},
        ]

        result, progress = self._restore_two_disks([{}, {}], boot_order=boot_order)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(FakeVCenterNode.boot_order_calls), 1)
        call = FakeVCenterNode.boot_order_calls[0]
        self.assertEqual((call["vm_name"], call["boot_order"], call["vm_moref"]), ("demo-vm-restored", boot_order, "vm-restore-001"))
        messages = [str(update.get("message")) for update in progress]
        self.assertIn("Boot order restored: Hard disk 1 (PVSCSI 0:0)", messages)
        self.assertIn("CD/DVD drive was left out of the boot order: the restored VM has no CD/DVD drive", messages)
        self.assertEqual(result["result"]["boot_order"][0]["device"], "Hard disk 1 (PVSCSI 0:0)")

    def test_a_restore_point_without_a_boot_order_leaves_the_restored_vm_on_its_default(self) -> None:
        for boot_order in (None, []):
            with self.subTest(boot_order=boot_order):
                FakeVCenterNode.boot_order_calls = []

                result, _ = self._restore_two_disks([{}, {}], boot_order=boot_order)

                self.assertEqual(result["status"], "completed")
                self.assertEqual(FakeVCenterNode.boot_order_calls, [])
                self.assertIsNone(result["result"]["boot_order"])

    def _restore_two_disks(
        self,
        placements: list[dict[str, object]],
        boot_order: list[dict[str, object]] | None = None,
        during_tool=None,
        **parameters,
    ) -> tuple[dict[str, object], list[dict[str, object]]]:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        progress: list[dict[str, object]] = []
        with tempfile.TemporaryDirectory() as temp_dir:
            disks = []
            for index, placement in enumerate(placements, start=1):
                (pathlib.Path(temp_dir) / f"0{index}-demo-vm.vmdk").write_text("fake-vmdk", encoding="utf-8")
                disks.append(
                    {
                        "index": index,
                        "disk_label": f"Hard disk {index}",
                        "capacity_gb": 20,
                        "datastore_path": f"[ds-01] demo-vm/demo-vm_{index}.vmdk",
                        "destination_path": "",
                        "abr_path": str(pathlib.Path(temp_dir)),
                        "abr_backup_name": f"0{index}-demo-vm.vmdk",
                        "storage_mode": "local",
                        "store_mode": "full",
                        **placement,
                    }
                )
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "debian12_64Guest",
                            "num_cpu": 2,
                            "memory_mb": 2048,
                            "network_adapters": [],
                            **({"boot_order": boot_order} if boot_order is not None else {}),
                        },
                        "disks": disks,
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-placement", manifest_path)
            task = {
                "id": "task-restore-placement",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-placement",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-01.local",
                    "target_datastore_name": "ds-01",
                    "disk_type": "thin-provisioned",
                    "tool_path": EXISTING_TOOL_PATH,
                    **parameters,
                },
            }

            def run_tool(command: list[str], **kwargs) -> FakeCompletedProcess:
                if during_tool is not None and "restore" in command:
                    during_tool(command, kwargs)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with (
                patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}),
                patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped",
                    side_effect=run_tool,
                ),
            ):
                result = run_task(task, progress_callback=progress.append)
        return result, progress

    def test_two_disks_of_a_restore_are_written_at_the_same_time(self) -> None:
        tools = ToolsTogether()

        with patch.dict("os.environ", TWO_DISKS_AT_A_TIME):
            result, progress = self._restore_two_disks([{}, {}], during_tool=tools)

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(tools.most, 2)
        self.assertEqual([disk["index"] for disk in result["result"]["disks"]], [1, 2])
        messages = [str(event.get("message")) for event in progress]
        self.assertIn("Restoring 2 of the 2 disks of demo-vm-restored at a time", messages)
        self.assertTrue([text for text in messages if "disk 1/2: 40%, disk 2/2: 40%" in text], messages)

    def test_a_restore_over_soap_writes_one_disk_after_another(self) -> None:
        tools = ToolsTogether(1)

        with patch.dict("os.environ", TWO_DISKS_AT_A_TIME):
            result, progress = self._restore_two_disks([{}, {}], during_tool=tools, vsphere_transport="soap")

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(tools.most, 1)
        self.assertFalse([event for event in progress if "at a time" in str(event.get("message"))])

    def test_a_restore_keeps_the_relocation_block_in_its_task_until_it_is_lifted(self) -> None:
        for disks in ([{}], [{}, {}]):
            with self.subTest(disks=len(disks)):
                FakeVCenterNode.access_lock_releases = []

                result, progress = self._restore_two_disks(disks)

                self.assertEqual(result["status"], "completed", result)
                moref = FakeVCenterNode.access_lock_releases[0]["vm_moref"]
                self.assertEqual(FakeVCenterNode.access_lock_releases, [{"vm_name": "demo-vm-restored", "vm_moref": moref}])
                self.assertEqual(
                    [event["access_lock"] for event in progress if "access_lock" in event],
                    [{"vm_name": "demo-vm-restored", "vm_moref": moref, "endpoint": "vCenter"}, None],
                )
                self.assertEqual([event["warning"] for event in progress if event.get("warning")], [])

    def test_a_restore_whose_relocation_block_cannot_be_lifted_warns_and_leaves_it_to_the_retry(self) -> None:
        FakeVCenterNode.raise_on_release_access_lock = TimeoutError("vc.local:443 did not answer within 10s")
        for parameters, set_for in (({}, "restore"), ({"replica_marker": "marker"}, "replication")):
            with self.subTest(set_for=set_for):
                result, progress = self._restore_two_disks([{}], **parameters)

                self.assertEqual(result["status"], "completed", result)
                [warning] = [event["warning"]["message"] for event in progress if event.get("warning")]
                self.assertEqual(
                    warning,
                    f"Could not lift the block on relocating VM demo-vm-restored that the data mover set for this {set_for}, so "
                    "Storage vMotion and DRS cannot move the VM yet: vCenter vc.local cannot be reached (vc.local:443 did not "
                    "answer within 10s). The server keeps retrying.",
                )
                kept = [event["access_lock"] for event in progress if "access_lock" in event][-1]
                self.assertEqual((kept["vm_name"], kept["retry_noted"]), ("demo-vm-restored", True))

    def test_the_block_of_a_temporary_vm_that_cannot_be_lifted_is_no_warning(self) -> None:
        FakeVCenterNode.raise_on_release_access_lock = TimeoutError("vc.local:443 did not answer within 10s")

        result, progress = self._restore_two_disks([{}], replica_marker="marker", temporary_vm=True)
        in_place, updates = self._run_in_place_restore("task-in-place-block")

        self.assertEqual((result["status"], in_place["status"]), ("completed", "completed"), (result, in_place))
        self.assertEqual([event["warning"] for event in [*progress, *updates] if event.get("warning")], [])
        self.assertIsNotNone([event["access_lock"] for event in progress if "access_lock" in event][-1])
        noted = [event["access_lock"] for event in updates if "access_lock" in event]
        self.assertEqual([bool(lock) for lock in noted], [True, False])

    def test_a_restore_over_soap_sets_no_block(self) -> None:
        result, progress = self._restore_two_disks([{}], vsphere_transport="soap")

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([event for event in progress if "access_lock" in event], [])

    def test_a_restore_stopped_while_the_block_is_lifted_leaves_it_to_the_retry_without_a_warning(self) -> None:
        FakeVCenterNode.raise_on_release_access_lock = TaskStopRequested("Session stop requested")

        _, progress = self._restore_two_disks([{}])

        self.assertIsNotNone([event["access_lock"] for event in progress if "access_lock" in event][-1])
        self.assertFalse([event for event in progress if "relocating" in str(event.get("message"))])

    def test_a_failed_restore_forgets_the_block_with_the_vm_it_removed_and_keeps_it_with_a_vm_it_left(self) -> None:
        def during(command: list[str], kwargs: dict) -> None:
            raise OSError("the disk failed")

        def left(*_args, **_kwargs):
            raise RuntimeError("vCenter is unreachable")

        for destroy, kept in ((FakeVCenterNode.destroy_vm, False), (left, True)):
            with self.subTest(kept=kept), patch.object(FakeVCenterNode, "destroy_vm", destroy):
                FakeVCenterNode.access_lock_releases = []

                result, progress = self._restore_two_disks([{}], during_tool=during)

                self.assertEqual(result["status"], "failed", result)
                self.assertEqual([event["access_lock"] for event in progress if "access_lock" in event][-1] is not None, kept)
                self.assertEqual(FakeVCenterNode.access_lock_releases, [])

    def test_a_disk_that_fails_to_restore_stops_the_other_and_removes_the_vm(self) -> None:
        both = threading.Barrier(2)

        def during(command: list[str], kwargs: dict) -> None:
            kwargs["on_progress"](5, 0)
            both.wait(10)
            if any("02-" in part for part in command):
                raise OSError("the second disk failed")
            for _ in range(200):
                if kwargs["should_cancel"]():
                    raise ProcessCancelled("cancellation requested")
                time.sleep(0.05)

        with patch.dict("os.environ", TWO_DISKS_AT_A_TIME):
            result, _ = self._restore_two_disks([{}, {}], during_tool=during)

        self.assertEqual(result["status"], "failed", result)
        self.assertIn("the second disk failed", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.destroyed_vms, ["demo-vm-restored"])

    def test_hostagent_vm_restore_recreates_an_eager_zeroed_source_disk(self) -> None:
        FakeVCenterNode.service_type = "HostAgent"
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "esxi.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "root", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "debian12_64Guest",
                            "num_cpu": 2,
                            "memory_mb": 2048,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "capacity_gb": 20,
                                "datastore_path": "[ds-01] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                                "source_disk_eager_zeroed": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-hostagent-eager", manifest_path)

            task = {
                "id": "task-hostagent-restore-eager",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-hostagent-eager",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-01.local",
                    "target_datastore_name": "ds-01",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.created_managed_disks[0]["disk_type_code"], 5)
        self.assertTrue(FakeVCenterNode.created_managed_disks[0]["eager_zeroed"])
        self.assertFalse(FakeVCenterNode.attachments[0]["thin_provisioned"])
        self.assertTrue(FakeVCenterNode.attachments[0]["eager_zeroed"])

    def test_a_host_whose_license_refuses_a_restore_is_named(self) -> None:
        from pyVmomi import vim

        said = "Current license or ESXi version prohibits execution of the requested operation."

        def on_the_call(*_args, **_kwargs):
            raise vim.fault.RestrictedVersion(msg=said)

        def in_the_task(*_args, **_kwargs):
            failure = RuntimeError(f"vCenter task failed: {said}")
            failure.__cause__ = vim.fault.RestrictedVersion(msg=said)
            raise RuntimeError("Could not create VM 'demo-vm-restored'") from failure

        for refuse in (on_the_call, in_the_task):
            with self.subTest(refuse=refuse.__name__), patch.object(FakeVCenterNode, "create_vm_shell", refuse):
                result, _ = self._restore_two_disks([{}])

                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(
                    result["result"]["message"],
                    "The license of ESXi host esx-01.local does not allow restores: a license that includes them is needed "
                    "(VMware says: Current license or ESXi version prohibits execution of the requested operation)",
                )

    def test_vm_restore_rejects_unsupported_disk_type_before_creating_vm(self) -> None:
        FakeVCenterNode.service_type = "HostAgent"
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "esxi.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "root", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "debian12_64Guest",
                            "num_cpu": 2,
                            "memory_mb": 2048,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "capacity_gb": 20,
                                "datastore_path": "[ds-01] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-sesparse", manifest_path)

            task = {
                "id": "task-hostagent-restore-vm-sesparse",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-sesparse",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-01.local",
                    "target_datastore_name": "ds-01",
                    "disk_type": 8,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertIn(
            "disk type must be one of: original, thin-provisioned, thick-provisioned, or eager-zeroed",
            result["result"]["message"],
        )
        self.assertEqual(FakeVCenterNode.created_vms, [])

    def test_vm_restore_rolls_back_created_vm_when_restore_fails(self) -> None:
        FakeVCenterNode.service_type = "HostAgent"
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "esxi.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "root", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "debian12_64Guest",
                            "num_cpu": 2,
                            "memory_mb": 2048,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "capacity_gb": 20,
                                "datastore_path": "[ds-01] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-rollback", manifest_path)

            task = {
                "id": "task-hostagent-restore-vm-fail",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-rollback",
                    "target_vm_name": "demo-vm-restored-fail",
                    "target_host_name": "esx-01.local",
                    "target_datastore_name": "ds-01",
                    "disk_type": 5,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                raise AssertionError("clone should not run after managed disk creation failure")

            def fake_create_managed_disk(**kwargs):
                raise RuntimeError("spec.diskType invalid")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch.object(FakeVCenterNode, "create_managed_disk", side_effect=fake_create_managed_disk):
                    with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                        result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertIn("spec.diskType invalid", result["result"]["message"])
        self.assertIn("demo-vm-restored-fail", FakeVCenterNode.destroyed_vms)
        self.assertEqual(
            FakeVCenterNode.destroyed_vm_requests[-1],
            {"vm_name": "demo-vm-restored-fail", "vm_moref": "vm-restore-001"},
        )

    def test_vcenter_vm_restore_does_not_swap_disks_when_uuid_is_placeholder(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "LNX-EFI-M",
                "payload": {},
            }
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path1 = pathlib.Path(temp_dir) / "01-LNX-EFI-M.vmdk"
            backup_path2 = pathlib.Path(temp_dir) / "02-LNX-EFI-M_1.vmdk"
            backup_path1.write_text("fake-vmdk-32gb", encoding="utf-8")
            backup_path2.write_text("fake-vmdk-64gb", encoding="utf-8")

            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "LNX-EFI-M",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[data1] LNX-EFI-M/LNX-EFI-M.vmdk",
                                "destination_path": "",
                                "capacity_gb": 32,
                                "uuid": "N/A",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-LNX-EFI-M.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            },
                            {
                                "index": 2,
                                "disk_label": "Hard disk 2",
                                "datastore_path": "[data1] LNX-EFI-M/LNX-EFI-M_1.vmdk",
                                "destination_path": "",
                                "capacity_gb": 64,
                                "uuid": "N/A",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "02-LNX-EFI-M_1.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-placeholder-uuid", manifest_path)

            task = {
                "id": "task-vcenter-restore-vm-placeholder-uuid",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-placeholder-uuid",
                    "target_vm_name": "LNX-EFI-M-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "data2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        payload = result["result"]
        self.assertEqual(payload["disk_count"], 2)

        disk_layout = FakeVCenterNode.created_vms[0]["disk_layout"]

        self.assertEqual(disk_layout[0]["file_name"], "01-LNX-EFI-M.vmdk")
        self.assertEqual(disk_layout[0]["capacity_gb"], 32.0)
        self.assertEqual(disk_layout[1]["file_name"], "02-LNX-EFI-M_1.vmdk")
        self.assertEqual(disk_layout[1]["capacity_gb"], 64.0)

        self.assertEqual(len(recorded_commands), 2)

        first_source = recorded_commands[0][recorded_commands[0].index("--name") + 1]
        first_target = recorded_commands[0][recorded_commands[0].index("--vmdk") + 1]

        second_source = recorded_commands[1][recorded_commands[1].index("--name") + 1]
        second_target = recorded_commands[1][recorded_commands[1].index("--vmdk") + 1]

        self.assertEqual(first_source, "01-LNX-EFI-M.vmdk")
        self.assertIn("01-LNX-EFI-M.vmdk", first_target)
        self.assertEqual(second_source, "02-LNX-EFI-M_1.vmdk")
        self.assertIn("02-LNX-EFI-M_1.vmdk", second_target)
        self.assertNotEqual(second_source, first_source)


    def test_vcenter_incremental_backup_without_cbt_change_id_falls_back_to_full(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            }
        ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "",
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-no-cbt",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]

        self.assertEqual(payload["backup_mode"], "incremental-full-fallback")
        self.assertTrue(payload["incremental_full_fallback_used"])
        self.assertNotIn("store_mode", payload["disks"][0])
        self.assertEqual(len(recorded_commands), 1)
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "IncrementalFallbackToFull")
        self.assertEqual(payload["processed_bytes"], 40 * 1024**3)

        command = recorded_commands[0]

        self.assertEqual(command[1], "backup")
        self.assertNotIn("--type", command)
        self.assertEqual(FakeVCenterNode.change_id_checks, [])
        self.assertEqual(FakeVCenterNode.changed_area_queries, [])
        self._assert_abr_mode_file(command)

    def test_vcenter_incremental_backup_falls_back_to_full_when_disk_capacity_changed(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            }
        ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                                "capacity_gb": 30,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-capacity-changed",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]

        self.assertEqual(payload["backup_mode"], "full")
        self.assertFalse(payload["incremental_full_fallback_used"])
        self.assertTrue(payload["vm_config_changed_full_required"])
        self.assertNotIn("store_mode", payload["disks"][0])
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "VmConfigurationChanged")

        self.assertEqual(FakeVCenterNode.change_id_checks, [])
        self.assertEqual(FakeVCenterNode.changed_area_queries, [])

        command = recorded_commands[0]
        # A full backup is the absence of --type incremental.
        self.assertNotIn("--type", command)
        self.assertNotIn("--change-id", command)
        self._assert_abr_mode_file(command)

    def test_vcenter_backup_records_the_live_disk_uuid_when_the_catalog_has_none(self) -> None:
        """A manifest must carry the UUID the guest identifies its disk by.

        Catalogs written before the collector read the right backing field hold
        no UUID at all, and a restore without one hands the guest a disk it does
        not recognise -- Windows then re-signatures the GPT and fails to boot.
        The backup takes the value live rather than waiting for a rescan.
        """
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1-N/A"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1-N/A",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": None,
                    "capacity_gb": 40,
                },
            },
        }

        def live_disk(self, vm_name: str) -> list[dict[str, object]]:
            return [
                {
                    "disk_label": "Hard disk 1",
                    "capacity_gb": 40,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "6000C292-d2c6-df32-2e38-2d46be8d7a29",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                }
            ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-backup-live-disk-uuid",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", live_disk):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            result["result"]["disks"][0]["uuid"], "6000C292-d2c6-df32-2e38-2d46be8d7a29"
        )
        # The catalog entry itself stays as the last scan left it.
        catalog_disk = RESOURCES_BY_HV["hv-vc"][("disk", "vm-uuid-1-disk-1-N/A")]
        self.assertIsNone(catalog_disk["payload"]["uuid"])

    def test_vcenter_incremental_backup_detects_resize_not_yet_seen_by_inventory_rescan(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1-disk-uuid-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "capacity_gb": 16,
                },
            },
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            }
        ]

        def resized_disk(self, vm_name: str) -> list[dict[str, object]]:
            return [
                {
                    "disk_label": "Hard disk 1",
                    "capacity_gb": 20,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                }
            ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                                "capacity_gb": 16,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-resize-before-rescan",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", resized_disk):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]

        self.assertTrue(payload["vm_config_changed_full_required"])
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "VmConfigurationChanged")
        self.assertEqual(payload["disks"][0]["capacity_gb"], 20)

        command = recorded_commands[0]
        self.assertNotIn("--type", command)
        self.assertNotIn("--change-id", command)

        catalog_disk = RESOURCES_BY_HV["hv-vc"][("disk", "vm-uuid-1-disk-1-disk-uuid-1")]
        self.assertEqual(catalog_disk["payload"]["capacity_gb"], 16)

    def test_vcenter_incremental_backup_escalates_whole_vm_to_full_when_one_disk_capacity_changed(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            },
            {
                "disk_label": "Hard disk 2",
                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                "change_id": "change-101",
                "uuid": "disk-uuid-2",
                "controller_key": 1000,
                "unit_number": 1,
                "key": 2001,
            },
        ]

        def two_disks(self, vm_name: str) -> list[dict[str, object]]:
            return [
                {
                    "disk_label": "Hard disk 1",
                    "capacity_gb": 40,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
                {
                    "disk_label": "Hard disk 2",
                    "capacity_gb": 10,
                    "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                    "uuid": "disk-uuid-2",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
            ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                                "capacity_gb": 30,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            },
                            {
                                "index": 2,
                                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                                "uuid": "disk-uuid-2",
                                "change_id": "change-100",
                                "capacity_gb": 10,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "02-demo-vm_1.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-multidisk-partial-resize",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", two_disks):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]
        disks_by_index = {disk["index"]: disk for disk in payload["disks"]}

        self.assertNotIn("store_mode", disks_by_index[1])
        self.assertNotIn("store_mode", disks_by_index[2])

        self.assertFalse(payload["incremental_full_fallback_used"])
        self.assertTrue(payload["vm_config_changed_full_required"])
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "VmConfigurationChanged")

        inc_commands = [c for c in recorded_commands if "incremental" in c]
        full_commands = [c for c in recorded_commands if c not in inc_commands]
        self.assertEqual(len(full_commands), 2)
        self.assertEqual(len(inc_commands), 0)

    def test_vcenter_incremental_backup_auto_fulls_whole_vm_when_a_disk_is_added_since_the_parent_backup(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            },
            {
                "disk_label": "Hard disk 2",
                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                "change_id": "change-101",
                "uuid": "disk-uuid-2",
                "controller_key": 1000,
                "unit_number": 1,
                "key": 2001,
            },
        ]

        def two_disks(self, vm_name: str) -> list[dict[str, object]]:
            return [
                {
                    "disk_label": "Hard disk 1",
                    "capacity_gb": 30,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
                {
                    "disk_label": "Hard disk 2",
                    "capacity_gb": 20,
                    "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                    "uuid": "disk-uuid-2",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
            ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []
        progress_updates: list[dict[str, object]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                                "capacity_gb": 30,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-new-disk",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", two_disks):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task, progress_callback=progress_updates.append)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]
        disks_by_index = {disk["index"]: disk for disk in payload["disks"]}

        self.assertNotIn("store_mode", disks_by_index[1])
        self.assertNotIn("store_mode", disks_by_index[2])
        self.assertEqual(disks_by_index[2]["change_id"], "change-101")
        self.assertEqual(disks_by_index[2]["uuid"], "disk-uuid-2")

        self.assertFalse(payload["incremental_full_fallback_used"])
        self.assertTrue(payload["vm_config_changed_full_required"])
        self.assertEqual(payload["backup_mode"], "full")
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "VmConfigurationChanged")

        inc_commands = [c for c in recorded_commands if "incremental" in c]
        full_commands = [c for c in recorded_commands if c not in inc_commands]
        self.assertEqual(len(full_commands), 2)
        self.assertEqual(len(inc_commands), 0)

        messages = " ".join(str(update.get("message") or "") for update in progress_updates)
        self.assertIn("VM configuration changed", messages)

    def _vm_with_an_independent_disk(self, live_disks: list[dict[str, object]]) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            **{
                ("disk", f"vm-uuid-1-disk-{index}"): {
                    "resource_type": "disk",
                    "external_id": f"vm-uuid-1-disk-{index}",
                    "name": disk["disk_label"],
                    "payload": {
                        "vm_id": "vm-uuid-1",
                        "datastore_path": disk["datastore_path"],
                        "uuid": disk["uuid"],
                        "capacity_gb": disk["capacity_gb"],
                    },
                }
                for index, disk in enumerate(live_disks, start=1)
            },
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": disk["disk_label"],
                "datastore_path": disk["datastore_path"],
                "change_id": f"change-{index}01",
                "uuid": disk["uuid"],
                "controller_key": 1000,
                "unit_number": index - 1,
                "key": 1999 + index,
            }
            for index, disk in enumerate(live_disks, start=1)
        ]

    def _run_demo_vcenter_backup(self, **parameters: object) -> tuple[dict[str, object], list[dict[str, object]], dict[str, object] | None]:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        progress_updates: list[dict[str, object]] = []
        manifest: dict[str, object] | None = None
        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-quiesce",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH, **parameters},
            }
            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": types.SimpleNamespace(VCenterNode=FakeVCenterNode)}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_backup.run_capped",
                    side_effect=lambda command, **kwargs: FakeCompletedProcess(returncode=0, stdout="ok"),
                ):
                    result = run_task(task, progress_callback=progress_updates.append)
            if (result.get("result") or {}).get("point_id"):
                manifest = _written_manifest(result)
        return result, [update["warning"] for update in progress_updates if isinstance(update.get("warning"), dict)], manifest

    def test_a_quiesced_backup_is_recorded_as_such_without_a_warning(self) -> None:
        result, warnings, manifest = self._run_demo_vcenter_backup()

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["consistency"], "quiesced")
        self.assertIsNone(result["result"]["consistency_reason"])
        self.assertEqual(manifest["consistency"], "quiesced")
        self.assertEqual(warnings, [])
        self.assertEqual(FakeVCenterNode.snapshot_quiesce_requests, [True])

    def test_a_crash_consistent_backup_says_why_in_a_warning(self) -> None:
        for tools, reason, cause in (
            ("toolsNotRunning", "tools_not_running", "VMware Tools is not running"),
            ("toolsNotInstalled", "tools_not_installed", "VMware Tools is not installed"),
        ):
            with self.subTest(tools=tools):
                FakeVCenterNode.snapshot_quiesce_requests.clear()
                FakeVCenterNode.snapshot_quiesced = False
                FakeVCenterNode.tools_status = tools

                result, warnings, manifest = self._run_demo_vcenter_backup()

                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["result"]["consistency"], "crash_consistent")
                self.assertEqual(result["result"]["consistency_reason"], reason)
                self.assertEqual(manifest["consistency_reason"], reason)
                self.assertEqual(
                    warnings,
                    [{"code": "crash_consistent", "message": f"{cause} in VM demo-vm: the backup is crash-consistent", "vm_name": "demo-vm"}],
                )

    def test_a_powered_off_vm_is_backed_up_as_consistent_without_a_warning(self) -> None:
        for tools in ("toolsNotRunning", "toolsNotInstalled"):
            with self.subTest(tools=tools):
                FakeVCenterNode.snapshot_quiesce_requests.clear()
                FakeVCenterNode.snapshot_quiesced = False
                FakeVCenterNode.tools_status = tools
                FakeVCenterNode.power_state = "poweredOff"

                result, warnings, manifest = self._run_demo_vcenter_backup()

                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["result"]["consistency"], "crash_consistent")
                self.assertEqual(result["result"]["consistency_reason"], "vm_not_running")
                self.assertEqual(manifest["consistency_reason"], "vm_not_running")
                self.assertEqual(warnings, [])

    def test_a_suspended_vm_still_gets_the_crash_consistent_warning(self) -> None:
        FakeVCenterNode.snapshot_quiesce_requests.clear()
        FakeVCenterNode.snapshot_quiesced = False
        FakeVCenterNode.tools_status = "toolsNotRunning"
        FakeVCenterNode.power_state = "suspended"

        result, warnings, _manifest = self._run_demo_vcenter_backup()

        self.assertEqual(result["result"]["consistency_reason"], "tools_not_running")
        self.assertEqual([warning["code"] for warning in warnings], ["crash_consistent"])

    def test_a_failed_quiesce_fails_the_session_by_default_and_says_what_to_fix(self) -> None:
        from python.srv.plugins.hypervisor import QuiesceFailedError

        FakeVCenterNode.quiesce_failure = QuiesceFailedError("demo-vm", "Custom quiesce script failed.")

        result, warnings, _manifest = self._run_demo_vcenter_backup()

        self.assertEqual(result["status"], "failed")
        message = str(result["error"]) if result.get("error") else str((result.get("result") or {}).get("message"))
        self.assertIn("for the backup snapshot: Custom quiesce script failed. The usual cause", message)
        self.assertIn("/etc/vmware-tools/backupScripts.d/", message)
        self.assertEqual(FakeVCenterNode.snapshot_quiesce_requests, [True])
        self.assertEqual(FakeVCenterNode.snapshots_created, [])
        self.assertEqual(warnings, [])

    def test_a_failed_quiesce_falls_back_to_a_crash_consistent_backup_when_the_job_allows_it(self) -> None:
        from python.srv.plugins.hypervisor import QuiesceFailedError

        FakeVCenterNode.quiesce_failure = QuiesceFailedError("demo-vm", "Custom quiesce script failed.")

        result, warnings, manifest = self._run_demo_vcenter_backup(on_quiesce_failure="crash_consistent")

        self.assertEqual(result["status"], "completed")
        self.assertEqual(FakeVCenterNode.snapshot_quiesce_requests, [True, False])
        self.assertEqual(FakeVCenterNode.snapshots_created, ["demo-vm-snapshot"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])
        self.assertEqual(result["result"]["consistency"], "crash_consistent")
        self.assertEqual(result["result"]["consistency_reason"], "quiesce_failed")
        self.assertEqual(manifest["consistency"], "crash_consistent")
        self.assertEqual([warning["code"] for warning in warnings], ["quiesce_failed"])
        self.assertIn("demo-vm: Custom quiesce script failed. The job", warnings[0]["message"])
        self.assertIn("crash-consistent", warnings[0]["message"])

    def test_the_crash_consistent_retry_creates_the_snapshot_under_the_name_already_recorded(self) -> None:
        from python.srv.plugins.hypervisor import QuiesceFailedError

        FakeVCenterNode.quiesce_failure = QuiesceFailedError("demo-vm", "Custom quiesce script failed.")
        names: list[str | None] = []
        real_create = FakeVCenterNode.create_backup_snapshot

        def create(node, vm_name: str, *, quiesce: bool = True, snapshot_name: str | None = None) -> str:
            names.append(snapshot_name)
            return real_create(node, vm_name, quiesce=quiesce, snapshot_name=snapshot_name)

        with patch.object(FakeVCenterNode, "create_backup_snapshot", create):
            result, _warnings, _manifest = self._run_demo_vcenter_backup(on_quiesce_failure="crash_consistent")

        self.assertEqual(result["status"], "completed")
        self.assertEqual(names, ["demo-vm-snapshot", "demo-vm-snapshot"])

    def test_an_independent_disk_is_skipped_with_a_warning_and_the_other_disks_are_backed_up(self) -> None:
        live_disks = [
            {
                "disk_label": "Hard disk 1",
                "capacity_gb": 30,
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "uuid": "disk-uuid-1",
                "disk_mode": "persistent",
                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                "source_disk_type_name": "vmfs_thin",
            },
            {
                "disk_label": "Hard disk 2",
                "capacity_gb": 1,
                "datastore_path": "[datastore1] demo-vm/extra.vmdk",
                "uuid": "disk-uuid-2",
                "disk_mode": "independent_persistent",
                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                "source_disk_type_name": "vmfs_thin",
            },
        ]
        self._vm_with_an_independent_disk(live_disks)
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []
        progress_updates: list[dict[str, object]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                                "capacity_gb": 30,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-independent-disk",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", lambda self, vm_name: [dict(d) for d in live_disks]):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task, progress_callback=progress_updates.append)
            manifest = _written_manifest(result)

        self.assertEqual(result["status"], "completed")
        payload = result["result"]
        self.assertEqual(payload["resolved_backup_type"], "Incremental")
        self.assertFalse(payload["vm_config_changed_full_required"])
        self.assertEqual([disk["datastore_path"] for disk in payload["disks"]], ["[datastore1] demo-vm/demo-vm.vmdk"])
        self.assertFalse(any("extra.vmdk" in " ".join(command) for command in recorded_commands))
        self.assertEqual(
            [(disk["datastore_path"], disk["disk_mode"]) for disk in payload["skipped_disks"]],
            [("[datastore1] demo-vm/extra.vmdk", "independent_persistent")],
        )
        self.assertEqual(manifest["skipped_disks"], payload["skipped_disks"])

        warnings = [update["warning"] for update in progress_updates if update.get("warning")]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["datastore_path"], "[datastore1] demo-vm/extra.vmdk")
        self.assertIn("[datastore1] demo-vm/extra.vmdk", warnings[0]["message"])
        self.assertIn("independent disks are not part of a VM snapshot", warnings[0]["message"])
        self.assertIn("dependent mode", warnings[0]["message"])

    def test_a_vm_whose_disks_are_all_independent_is_refused_before_any_disk_is_read(self) -> None:
        live_disks = [
            {
                "disk_label": "Hard disk 1",
                "capacity_gb": 1,
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "uuid": "disk-uuid-1",
                "disk_mode": "independent_nonpersistent",
                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                "source_disk_type_name": "vmfs_thin",
            },
        ]
        self._vm_with_an_independent_disk(live_disks)
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-only-independent-disks",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", lambda self, vm_name: [dict(d) for d in live_disks]):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task)

        self.assertEqual(result["status"], "failed")
        message = result["result"]["message"]
        self.assertIn("every disk of this VM is independent", message)
        self.assertIn("[datastore1] demo-vm/demo-vm.vmdk (independent_nonpersistent)", message)
        self.assertNotIn("access rights", message)
        self.assertEqual(recorded_commands, [])
        self.assertIn("demo-vm-snapshot", FakeVCenterNode.snapshots_removed)

    def test_vcenter_incremental_backup_reconciles_a_disk_added_since_the_last_inventory_rescan(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "capacity_gb": 30,
                },
            },
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            },
            {
                "disk_label": "Hard disk 2",
                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                "change_id": "change-101",
                "uuid": "disk-uuid-2",
                "controller_key": 1000,
                "unit_number": 1,
                "key": 2001,
            },
        ]

        def two_disks(self, vm_name: str) -> list[dict[str, object]]:
            return [
                {
                    "disk_label": "Hard disk 1",
                    "capacity_gb": 30,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
                {
                    "disk_label": "Hard disk 2",
                    "capacity_gb": 20,
                    "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                    "uuid": "disk-uuid-2",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
            ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []
        progress_updates: list[dict[str, object]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                                "capacity_gb": 30,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-stale-discovery-cache",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", two_disks):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task, progress_callback=progress_updates.append)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]
        disks_by_index = {disk["index"]: disk for disk in payload["disks"]}
        self.assertEqual(set(disks_by_index), {1, 2})
        self.assertNotIn("store_mode", disks_by_index[1])
        self.assertNotIn("store_mode", disks_by_index[2])
        self.assertTrue(payload["vm_config_changed_full_required"])
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "VmConfigurationChanged")

        messages = " ".join(str(update.get("message") or "") for update in progress_updates)
        self.assertIn("VM configuration change detected", messages)
        self.assertIn("performing a full backup of the entire VM", messages)

    def test_vcenter_incremental_backup_excludes_a_disk_removed_since_the_last_inventory_rescan(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "capacity_gb": 30,
                },
            },
            ("disk", "vm-uuid-1-disk-2"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-2",
                "name": "Hard disk 2",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                    "uuid": "disk-uuid-2",
                    "capacity_gb": 20,
                },
            },
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            },
        ]

        def one_disk(self, vm_name: str) -> list[dict[str, object]]:
            return [
                {
                    "disk_label": "Hard disk 1",
                    "capacity_gb": 30,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
            ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []
        progress_updates: list[dict[str, object]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                                "capacity_gb": 30,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            },
                            {
                                "index": 2,
                                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                                "uuid": "disk-uuid-2",
                                "change_id": "change-100",
                                "capacity_gb": 20,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "02-demo-vm_1.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-removed-disk",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", one_disk):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task, progress_callback=progress_updates.append)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]
        disks_by_uuid = {disk["uuid"]: disk for disk in payload["disks"]}
        self.assertEqual(set(disks_by_uuid), {"disk-uuid-1"})
        self.assertFalse(payload["vm_config_changed_full_required"])
        self.assertEqual(payload["resolved_backup_type"], "Incremental")

        messages = " ".join(str(update.get("message") or "") for update in progress_updates)
        self.assertIn("VM configuration change detected", messages)
        self.assertIn("1 disk(s) removed since the last inventory scan", messages)

    def test_vcenter_force_full_backup_excludes_a_disk_removed_since_the_last_inventory_rescan(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "capacity_gb": 30,
                },
            },
            ("disk", "vm-uuid-1-disk-2"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-2",
                "name": "Hard disk 2",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                    "uuid": "disk-uuid-2",
                    "capacity_gb": 20,
                },
            },
        }

        def one_disk(self, vm_name: str) -> list[dict[str, object]]:
            return [
                {
                    "disk_label": "Hard disk 1",
                    "capacity_gb": 30,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
            ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []
        progress_updates: list[dict[str, object]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-force-full-removed-disk",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.object(FakeVCenterNode, "get_vm_disks", one_disk):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                        result = run_task(task, progress_callback=progress_updates.append)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]
        self.assertEqual(payload["disk_count"], 1)
        disks_by_uuid = {disk["uuid"]: disk for disk in payload["disks"]}
        self.assertEqual(set(disks_by_uuid), {"disk-uuid-1"})

        messages = " ".join(str(update.get("message") or "") for update in progress_updates)
        self.assertIn("VM configuration change detected", messages)
        self.assertIn("1 disk(s) removed since the last inventory scan", messages)

    def test_vcenter_differential_backup_falls_back_to_full_when_disk_capacity_changed(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            }
        ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "backup_mode": "full",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                                "capacity_gb": 30,
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-differential-capacity-changed",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "differential": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]

        self.assertFalse(payload["incremental_full_fallback_used"])
        self.assertTrue(payload["vm_config_changed_full_required"])
        self.assertNotIn("store_mode", payload["disks"][0])
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "VmConfigurationChanged")
        self.assertEqual(FakeVCenterNode.change_id_checks, [])
        self.assertEqual(FakeVCenterNode.changed_area_queries, [])

        command = recorded_commands[0]
        # A full backup is the absence of --type incremental.
        self.assertNotIn("--type", command)
        self.assertNotIn("--change-id", command)

    def test_vcenter_query_changed_areas_only_still_fails_without_cbt_change_id(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            }
        ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)
            
            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-query-only-no-cbt",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "query_changed_areas_only": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": "/missing/abr-vmdk-tool",
                },
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["error_type"], "VCenterBackupError")
        self.assertIn("did not return a CBT change ID", result["result"]["message"])

    def test_vcenter_query_changed_areas_only_still_fails_for_a_disk_added_since_the_parent_backup(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 1",
                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                "change_id": "change-001",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 0,
                "key": 2000,
            },
            {
                "disk_label": "Hard disk 2",
                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                "change_id": "change-101",
                "uuid": "disk-uuid-2",
                "controller_key": 1000,
                "unit_number": 1,
                "key": 2001,
            },
        ]

        def two_disks_second_is_new(self, vm_name: str) -> list[dict[str, object]]:
            return [
                {
                    "disk_label": "Hard disk 1",
                    "capacity_gb": 30,
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
                {
                    "disk_label": "Hard disk 2",
                    "capacity_gb": 20,
                    "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                    "uuid": "disk-uuid-2",
                    "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                    "source_disk_type_name": "vmfs_thin",
                },
            ]

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-000",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-query-only-new-disk",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "query_changed_areas_only": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": "/missing/abr-vmdk-tool",
                },
            }

            with patch.object(FakeVCenterNode, "get_vm_disks", two_disks_second_is_new):
                with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                    result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["error_type"], "VCenterBackupError")
        self.assertIn("was added to the VM after the parent backup", result["result"]["message"])

    def test_vcenter_incremental_backup_falls_back_to_full_when_cbt_cannot_get_changes(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.snapshot_change_ids = [
            {
                "disk_label": "Hard disk 2",
                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                "change_id": "change-002",
                "uuid": "disk-uuid-1",
                "controller_key": 1000,
                "unit_number": 1,
                "key": 2001,
            }
        ]
        FakeVCenterNode.raise_on_query_changed_disk_areas = FakeVimFault(
            "Error caused by file /vmfs/volumes/uuid/demo-vm/demo-vm_1.vmdk",
            fault_message_key="vim.hostd.vmsvc.cbt.cannotGetChanges",
        )

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm_1.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-001",
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "incremental",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-cbt-cannot-get-changes",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="Done")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed")

        payload = result["result"]

        self.assertEqual(payload["backup_mode"], "incremental-full-fallback")
        self.assertTrue(payload["incremental_full_fallback_used"])
        self.assertNotIn("store_mode", payload["disks"][0])
        self.assertEqual(len(recorded_commands), 1)
        self.assertEqual(payload["resolved_backup_type"], "ActiveFull")
        self.assertEqual(payload["resolved_backup_reason"], "IncrementalFallbackToFull")

        command = recorded_commands[0]

        self.assertEqual(command[1], "backup")
        self.assertNotIn("--type", command)
        self.assertEqual(len(FakeVCenterNode.change_id_checks), 1)
        self._assert_abr_mode_file(command)
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])

    def test_vcenter_incremental_backup_still_fails_for_unrelated_query_changed_areas_error(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.raise_on_query_changed_disk_areas = FakeVimFault(
            "Permission to perform this operation was denied.",
            fault_message_key="vim.fault.NoPermission",
        )

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-001",
                                "destination_path": "",
                                "abr_path": str(previous_task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "incremental",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-incremental-unrelated-error",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["error_type"], "FakeVimFault")
        self.assertIn("Permission to perform this operation was denied", result["result"]["message"])
        self.assertEqual(FakeVCenterNode.snapshots_removed, ["demo-vm-snapshot"])

    def test_vcenter_query_changed_areas_only_still_fails_when_cbt_cannot_get_changes(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            }
        }
        FakeVCenterNode.raise_on_query_changed_disk_areas = FakeVimFault(
            "Error caused by file /vmfs/volumes/uuid/demo-vm/demo-vm.vmdk",
            fault_message_key="vim.hostd.vmsvc.cbt.cannotGetChanges",
        )

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            previous_task_root = pathlib.Path(temp_dir) / "demo-vm" / "task-prev"
            previous_task_root.mkdir(parents=True, exist_ok=True)

            parent_manifest = previous_task_root / "manifest.json"
            parent_manifest.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "operation": "vm-backup",
                        "vm_name": "demo-vm",
                        "vm_external_id": "vm-uuid-1",
                        "created_at": "2026-04-20T09:00:00+00:00",
                        "disks": [
                            {
                                "index": 1,
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "change_id": "change-001",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            task = {
                "id": "task-vcenter-query-only-cbt-cannot-get-changes",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "incremental": True,
                    "query_changed_areas_only": True,
                    "destination_dir": temp_dir,
                    "parent_manifest_path": str(parent_manifest),
                    "tool_path": "/missing/abr-vmdk-tool",
                },
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["error_type"], "FakeVimFault")
        self.assertIn(
            "Error caused by file",
            result["result"]["message"],
        )

    def test_vcenter_vm_restore_succeeds_for_imported_point_with_no_discovered_source(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }

        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded_commands: list[list[str]] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            backup_path = pathlib.Path(temp_dir) / "01-demo-vm.vmdk"
            backup_path.write_text("fake-vmdk", encoding="utf-8")

            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "firmware": "efi",
                            "guest_os": "Ubuntu Linux (64-bit)",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                            "network_adapters": [
                                {
                                    "label": "Network adapter 1",
                                    "network": "VM Network",
                                    "connected": True,
                                }
                            ],
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-imported-1", manifest_path)

            task = {
                "id": "task-vcenter-restore-imported",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "imported-11111111-1111-1111-1111-111111111111",
                "source_resource_available": False,
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-imported-1",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                recorded_commands.append(command)
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                    result = run_task(task)

        self.assertEqual(result["status"], "completed", result.get("result"))
        payload = result["result"]

        self.assertEqual(payload["restore_mode"], "new-vm")
        self.assertEqual(payload["target_vm_name"], "demo-vm-restored")
        self.assertEqual(FakeVCenterNode.created_vms[0]["host_name"], "esx-dst.local")

        command = recorded_commands[0]

        self.assertEqual(command[1], "restore")

    def test_vcenter_vm_restore_does_not_need_the_source_to_still_be_discovered(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        task = {
            "id": "task-vcenter-restore-missing-resource",
            "status": "queued",
            "task_type": "restore",
            "hypervisor_id": "hv-vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-uuid-missing",
            "parameters": {
                "manifest_path": "/nonexistent/manifest.json",
                "point_id": "point-missing",
                "target_vm_name": "demo-vm-restored",
            },
        }

        result = run_task(task)

        self.assertEqual(result["status"], "failed")
        self.assertNotIn("no longer in the inventory", result["result"]["message"])
        self.assertIn("manifest", result["result"]["message"].lower())


    def _write_chain_manifest(
        self, root: "pathlib.Path", backup_name: str, store_mode: str
    ) -> "pathlib.Path":
        root.mkdir(parents=True, exist_ok=True)
        manifest_path = root / "manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "backup_mode": "full" if store_mode == "full" else "incremental",
                    "vm_name": "demo-vm",
                    "vm_config": {"guest_id": "ubuntu64Guest", "firmware": "efi"},
                    "disks": [
                        {
                            "index": 1,
                            "disk_label": "Hard disk 1",
                            "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                            "destination_path": "",
                            "abr_path": str(root),
                            "abr_backup_name": backup_name,
                            "storage_mode": "local",
                            "store_mode": store_mode,
                            "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                            "source_disk_type_name": "vmfs_thin",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return manifest_path

    def _register_synthetic_chain(self, temp_dir: str) -> dict[str, "pathlib.Path"]:
        base = pathlib.Path(temp_dir)
        manifests = {
            "full": self._write_chain_manifest(base / "task-full", "01-full.vmdk", "full"),
            "inc": self._write_chain_manifest(base / "task-inc", "01-inc.vmdk", "incremental"),
            "synthetic": self._write_chain_manifest(
                base / "task-synthetic", "01-synthetic.vmdk", "full"
            ),
            "inc2": self._write_chain_manifest(base / "task-inc2", "01-inc2.vmdk", "incremental"),
        }
        self._register_backup_point("point-full", manifests["full"])
        self._register_backup_point("point-inc", manifests["inc"], parent_point_id="point-full")
        # A synthetic full opens a new chain, so it records no parent — the same
        # shape register_backup_from_completed_task produces for any full.
        self._register_backup_point("point-synthetic", manifests["synthetic"])
        self._register_backup_point(
            "point-inc2", manifests["inc2"], parent_point_id="point-synthetic"
        )
        return manifests

    def _run_chain_restore(self, point_id: str, manifest_path: "pathlib.Path") -> list[list[str]]:
        self._register_vcenter_stand()
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        recorded: list[list[str]] = []

        task = {
            "id": f"task-restore-{point_id}",
            "status": "queued",
            "task_type": "restore",
            "hypervisor_id": "hv-vc",
            "resource_type": "virtual_machine",
            "resource_external_id": "vm-uuid-1",
            "parameters": {
                "manifest_path": str(manifest_path),
                "point_id": point_id,
                "target_vm_name": "demo-vm-restored",
                "target_host_name": "esx-dst.local",
                "target_datastore_name": "datastore2",
                "tool_path": EXISTING_TOOL_PATH,
            },
        }

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            recorded.append(command)
            return FakeCompletedProcess(returncode=0, stdout="ok")

        with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
            with patch("python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run):
                result = run_task(task)

        self.assertEqual(result["status"], "completed")
        return recorded

    def test_a_restore_from_a_synthetic_full_replays_only_that_one_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manifests = self._register_synthetic_chain(temp_dir)
            recorded = self._run_chain_restore("point-synthetic", manifests["synthetic"])

        names = [command[command.index("--name") + 1] for command in recorded]
        self.assertEqual(names, ["01-synthetic.vmdk"])

    def test_a_restore_from_an_increment_over_a_synthetic_stops_at_the_synthetic(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manifests = self._register_synthetic_chain(temp_dir)
            recorded = self._run_chain_restore("point-inc2", manifests["inc2"])

        names = [command[command.index("--name") + 1] for command in recorded]
        self.assertEqual(names, ["01-synthetic.vmdk", "01-inc2.vmdk"])
        self.assertNotIn("01-full.vmdk", names, "the pre-synthetic chain must not be replayed")
        self.assertNotIn("01-inc.vmdk", names)

    def test_every_layer_of_a_synthetic_chain_restores_onto_the_same_disk(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manifests = self._register_synthetic_chain(temp_dir)
            recorded = self._run_chain_restore("point-inc2", manifests["inc2"])

        targets = {command[command.index("--vmdk") + 1] for command in recorded}
        self.assertEqual(len(targets), 1)

    def test_a_synthetic_base_layer_is_restored_like_any_other_full(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manifests = self._register_synthetic_chain(temp_dir)
            synthetic = self._run_chain_restore("point-synthetic", manifests["synthetic"])
            FakeVCenterNode.created_vms.clear()
            plain_full = self._run_chain_restore("point-full", manifests["full"])

        self.assertNotIn("--force", synthetic[0])
        self.assertEqual("--force" in synthetic[0], "--force" in plain_full[0])

    def test_increments_over_a_synthetic_are_still_applied_with_force(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manifests = self._register_synthetic_chain(temp_dir)
            recorded = self._run_chain_restore("point-inc2", manifests["inc2"])

        self.assertNotIn("--force", recorded[0])
        self.assertIn("--force", recorded[1])

    def _register_vcenter_stand(self) -> None:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {"num_cpu": 2, "memory_mb": 4096},
            }
        }

    @staticmethod
    def _write_abr_artifacts(command: list[str]) -> None:
        artifact = abr_artifact_path(command)
        artifact.parent.mkdir(parents=True, exist_ok=True)
        (artifact.parent / f"{artifact.name}.abrd").write_bytes(b"x" * 4096)
        (artifact.parent / f"{artifact.name}.abri").write_bytes(b"i" * 128)

    @staticmethod
    def _files_under(root: "pathlib.Path") -> list[str]:
        return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())

    def _run_stopped_backup(self, fake_run, progress_callback=None) -> tuple[dict, str]:
        self._register_vcenter_stand()
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-stop",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "destination_dir": temp_dir,
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }
            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}), patch(
                "python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run
            ), patch(
                "python.srv.plugins.vcenter.vcenter_backup.remove_disk_tool_backup"
            ) as remove_mock, patch(
                "python.srv.plugins.vcenter.vcenter_backup.read_storage_backup_info",
                side_effect=StorageToolError("backup not found"),
            ):
                result = run_task(task, progress_callback=progress_callback)
            leftovers = self._files_under(pathlib.Path(temp_dir))

        self.removed_backup_names = [call.args[2] for call in remove_mock.call_args_list]
        return result, leftovers

    def test_a_backup_stopped_while_a_disk_is_copying_leaves_no_data_behind(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            self._write_abr_artifacts(command)
            raise ProcessCancelled("cancellation requested")

        result, leftovers = self._run_stopped_backup(fake_run)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(leftovers, [])
        self.assertIn("01-demo-vm.vmdk", self.removed_backup_names)

    def test_a_backup_stopped_after_a_disk_finished_leaves_no_data_behind(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            self._write_abr_artifacts(command)
            return FakeCompletedProcess(returncode=0, stdout="ok")

        def stop_once_the_disk_is_stored(update: dict) -> None:
            if str(update.get("message") or "").startswith("Stored disk"):
                raise TaskStopRequested("Session stop requested")

        result, leftovers = self._run_stopped_backup(fake_run, stop_once_the_disk_is_stored)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(leftovers, [])
        self.assertIn("01-demo-vm.vmdk", self.removed_backup_names)

    def test_a_disk_whose_folder_vanished_still_reports_what_the_tool_stored(self) -> None:
        stored_events: list[dict] = []

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            self._write_abr_artifacts(command)
            shutil.rmtree(abr_artifact_path(command).parent)
            return FakeCompletedProcess(
                returncode=0, stdout='{"status": "ok", "raw_data_size": 8192, "stored_data_size": 3000}'
            )

        def keep_stored(update: dict) -> None:
            if str(update.get("message") or "").startswith("Stored disk"):
                stored_events.append(dict(update))

        result, _leftovers = self._run_stopped_backup(fake_run, keep_stored)

        self.assertEqual(result["status"], "failed")
        self.assertTrue(stored_events)
        self.assertEqual(stored_events[-1]["transferred_bytes"], 3000)

    def test_a_backup_that_fails_after_a_disk_finished_leaves_no_data_behind(self) -> None:
        calls: list[int] = []

        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            calls.append(1)
            self._write_abr_artifacts(command)
            return FakeCompletedProcess(returncode=7, stderr="disk copy failed")

        result, leftovers = self._run_stopped_backup(fake_run)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(leftovers, [])

    @staticmethod
    def _failed_disk_open(command: list[str], **kwargs) -> FakeCompletedProcess:
        return FakeCompletedProcess(
            returncode=7,
            stderr="Error: failed to open disk '[datastore1] demo-vm/demo-vm.vmdk': Unknown error",
        )

    def _failed_backup_message(self, changes: list) -> tuple[str, object]:
        started = datetime(2026, 10, 9, 17, 33, 9, tzinfo=timezone.utc)
        with patch.object(FakeVCenterNode, "server_time", create=True, return_value=started), patch.object(
            FakeVCenterNode, "vm_changes_since", create=True, return_value=changes
        ) as asked:
            result, _leftovers = self._run_stopped_backup(self._failed_disk_open)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(asked.call_args.args[2], started)
        return str((result.get("result") or {}).get("message") or ""), asked

    def test_a_failed_backup_says_the_vm_was_powered_off_and_deleted_while_it_ran(self) -> None:
        at = datetime(2026, 10, 9, 17, 33, 41, tzinfo=timezone.utc)
        admin = "VSPHERE.LOCAL\\Administrator"

        message, _asked = self._failed_backup_message([("powered off", admin, at), ("deleted", admin, at)])

        self.assertEqual(
            message,
            "VM 'demo-vm' was powered off, then deleted in vCenter by VSPHERE.LOCAL\\Administrator at 17:33:41 UTC "
            "while this backup ran, so its disks could not be read.",
        )

    def test_a_vm_deleted_on_an_esxi_host_is_told_as_gone_from_that_host(self) -> None:
        at = datetime(2026, 10, 9, 17, 33, 41, tzinfo=timezone.utc)

        with patch.object(FakeVCenterNode, "service_type", "HostAgent"):
            message, _asked = self._failed_backup_message(
                [("powered off", "root", at), ("deleted or removed from the inventory", "root", at)]
            )

        self.assertEqual(
            message,
            "VM 'demo-vm' was powered off, then deleted or removed from the inventory on ESXi host vc.local by root at "
            "17:33:41 UTC while this backup ran, so its disks could not be read.",
        )

    def test_different_people_are_each_named_with_their_own_action(self) -> None:
        at = datetime(2026, 10, 9, 17, 33, 41, tzinfo=timezone.utc)

        message, _asked = self._failed_backup_message([("powered off", "ops", at), ("removed from the inventory", "ci", at)])

        self.assertIn(
            "was powered off by ops at 17:33:41 UTC, then removed from the inventory by ci at 17:33:41 UTC in vCenter",
            message,
        )

    def test_a_vm_only_powered_off_keeps_the_real_failure_beside_it(self) -> None:
        at = datetime(2026, 10, 9, 17, 33, 41, tzinfo=timezone.utc)

        message, _asked = self._failed_backup_message([("powered off", "ops", at)])

        self.assertTrue(message.startswith("VM 'demo-vm' was powered off in vCenter by ops at 17:33:41 UTC while this backup ran. "))
        self.assertIn("Disk backup failed for [datastore1] demo-vm/demo-vm.vmdk", message)
        self.assertIn("Unknown error", message)

    def test_a_failed_backup_of_an_untouched_vm_keeps_its_own_message(self) -> None:
        with patch.object(
            FakeVCenterNode, "server_time", create=True, return_value=datetime(2026, 10, 9, tzinfo=timezone.utc)
        ), patch.object(FakeVCenterNode, "vm_changes_since", create=True, return_value=[]):
            result, _leftovers = self._run_stopped_backup(self._failed_disk_open)

        message = str((result.get("result") or {}).get("message") or "")
        self.assertIn("Disk backup failed for [datastore1] demo-vm/demo-vm.vmdk", message)
        self.assertNotIn("while this backup ran", message)

    def _backup_whose_data_mover_ends(self, returncode: int, stderr: str) -> tuple[str, list, list[str]]:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            self._write_abr_artifacts(command)
            return FakeCompletedProcess(returncode=returncode, stderr=stderr)

        with patch.object(
            FakeVCenterNode, "server_time", create=True, return_value=datetime(2026, 10, 9, tzinfo=timezone.utc)
        ), patch.object(FakeVCenterNode, "vm_changes_since", create=True, return_value=[]), self.assertLogs(
            "python.srv.plugins.vcenter.vcenter_backup", level="ERROR"
        ) as logs:
            result, leftovers = self._run_stopped_backup(fake_run)
        self.assertEqual(result["status"], "failed")
        return str((result.get("result") or {}).get("message") or ""), leftovers, logs.output

    def test_a_data_mover_killed_mid_backup_is_reported_as_killed(self) -> None:
        message, leftovers, logs = self._backup_whose_data_mover_ends(
            -9, "Disk '[datastore1] demo-vm/demo-vm.vmdk' opened using transport mode 'nbd'\n"
        )

        self.assertEqual(
            message,
            "Disk backup failed for [datastore1] demo-vm/demo-vm.vmdk: the data mover ended unexpectedly: "
            "abr-vmdk-tool was terminated by signal 9 (SIGKILL) (SIGKILL usually comes from the kernel's "
            "out-of-memory killer; journalctl -k on the backup server shows it). Its last output: "
            "Disk '[datastore1] demo-vm/demo-vm.vmdk' opened using transport mode 'nbd'",
        )
        self.assertEqual(leftovers, [])
        self.assertTrue(any("terminated by signal 9 (SIGKILL)" in line for line in logs))

    def test_a_data_mover_that_exits_without_saying_why_is_reported_with_its_exit_code(self) -> None:
        message, _leftovers, logs = self._backup_whose_data_mover_ends(3, "Disk '[datastore1] x.vmdk' opened using transport mode 'nbd'")

        self.assertIn("the data mover ended unexpectedly: abr-vmdk-tool exited with code 3. Its last output: Disk", message)
        self.assertNotIn("out-of-memory", message)
        self.assertTrue(any("abr-vmdk-tool exited with code 3" in line for line in logs))

    def test_a_data_mover_that_reports_its_own_error_keeps_that_error_as_the_cause(self) -> None:
        message, _leftovers, logs = self._backup_whose_data_mover_ends(
            7, "Error: failed to open disk '[datastore1] demo-vm/demo-vm.vmdk': Unknown error"
        )

        self.assertEqual(
            message,
            "Disk backup failed for [datastore1] demo-vm/demo-vm.vmdk: "
            "Error: failed to open disk '[datastore1] demo-vm/demo-vm.vmdk': Unknown error",
        )
        self.assertTrue(any("(abr-vmdk-tool exited with code 7)" in line for line in logs))

    def test_without_the_vcenter_time_the_failure_is_not_explained_by_guesswork(self) -> None:
        with patch.object(FakeVCenterNode, "vm_changes_since", create=True) as asked:
            result, _leftovers = self._run_stopped_backup(self._failed_disk_open)

        self.assertEqual(result["status"], "failed")
        asked.assert_not_called()

    def _completed_disk_copy(self, command: list[str], **kwargs) -> FakeCompletedProcess:
        self._write_abr_artifacts(command)
        return FakeCompletedProcess(returncode=0, stdout="ok")

    def test_a_backup_is_flushed_to_stable_storage_before_it_completes(self) -> None:
        with patch("python.srv.plugins.vcenter.vcenter_backup.make_durable") as flushed:
            result, _leftovers = self._run_stopped_backup(self._completed_disk_copy)

        self.assertEqual(result["status"], "completed")
        flushed.assert_called_once()
        session_folder = pathlib.Path(flushed.call_args.args[0])
        self.assertEqual(session_folder.name, "task-vcenter-stop")
        self.assertIn(pathlib.Path(flushed.call_args.kwargs["up_to"]), session_folder.parents)

    def test_a_backup_that_cannot_be_flushed_fails_and_keeps_nothing(self) -> None:
        with patch(
            "python.srv.plugins.vcenter.vcenter_backup.make_durable", side_effect=OSError(5, "Input/output error")
        ):
            result, leftovers = self._run_stopped_backup(self._completed_disk_copy)

        self.assertEqual(result["status"], "failed")
        self.assertIn("could not be flushed to stable storage", str((result.get("result") or {}).get("message")))
        self.assertEqual(leftovers, [])

    def test_a_single_disk_restore_stopped_mid_disk_settles_stopped(self) -> None:
        self._register_vcenter_stand()
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {
                            "guest_id": "ubuntu64Guest",
                            "firmware": "efi",
                            "num_cpu": 2,
                            "memory_mb": 4096,
                        },
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-vm-1", manifest_path)

            task = {
                "id": "task-vcenter-restore-stop",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-vm-1",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                raise ProcessCancelled("cancellation requested")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run
                ):
                    result = run_task(task)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["result"]["message"], "Session stop requested")
        self.assertEqual(len(FakeVCenterNode.created_vms), 1)
        self.assertEqual(
            FakeVCenterNode.destroyed_vms, [FakeVCenterNode.created_vms[0]["vm_name"]]
        )

    def test_a_restore_asks_the_data_mover_to_stop_when_the_session_is_cancelled(self) -> None:
        self._register_vcenter_stand()
        TASKS["task-vcenter-restore-cancel"] = {
            "id": "task-vcenter-restore-cancel",
            "cancel_requested": True,
        }
        self.addCleanup(TASKS.clear)
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)
        observed: list[bool] = []

        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = pathlib.Path(temp_dir) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "vm_name": "demo-vm",
                        "vm_config": {"guest_id": "ubuntu64Guest", "firmware": "efi"},
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "destination_path": "",
                                "abr_path": str(pathlib.Path(temp_dir)),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": 5,
                                "source_disk_type_name": "vmfs_flat",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-vm-cancel", manifest_path)

            task = {
                "id": "task-vcenter-restore-cancel",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-vm-cancel",
                    "target_vm_name": "demo-vm-restored",
                    "target_host_name": "esx-dst.local",
                    "target_datastore_name": "datastore2",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
                should_cancel = kwargs.get("should_cancel")
                observed.append(should_cancel is not None and should_cancel())
                return FakeCompletedProcess(returncode=0, stdout="ok")

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run
                ):
                    run_task(task)

        self.assertEqual(observed, [True])


    def _run_stopped_disk_restore(self, fake_run) -> dict:
        HYPERVISORS["hv-vc"] = {
            "id": "hv-vc",
            "kind": "vcenter",
            "metadata": {
                "host": "vc.local",
                "port": 443,
                "verify_ssl": False,
                "credentials": {"username": "administrator", "password": "secret"},
            },
        }
        RESOURCES_BY_HV["hv-vc"] = {
            ("virtual_machine", "vm-uuid-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-uuid-1",
                "name": "demo-vm",
                "payload": {},
            },
            ("disk", "vm-uuid-1-disk-1-disk-uuid-1"): {
                "resource_type": "disk",
                "external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "name": "Hard disk 1",
                "payload": {
                    "vm_id": "vm-uuid-1",
                    "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                    "uuid": "disk-uuid-1",
                },
            },
        }
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task_root = pathlib.Path(temp_dir) / "task-full"
            task_root.mkdir(parents=True, exist_ok=True)
            manifest_path = task_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "backup_mode": "full",
                        "vm_name": "demo-vm",
                        "disks": [
                            {
                                "index": 1,
                                "disk_label": "Hard disk 1",
                                "datastore_path": "[datastore1] demo-vm/demo-vm.vmdk",
                                "uuid": "disk-uuid-1",
                                "destination_path": "",
                                "abr_path": str(task_root),
                                "abr_backup_name": "01-demo-vm.vmdk",
                                "storage_mode": "local",
                                "store_mode": "full",
                                "source_disk_type_code": int(VddkDiskType.VMFS_THIN),
                                "source_disk_type_name": "vmfs_thin",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self._register_backup_point("point-disk-stop", manifest_path)

            task = {
                "id": "task-vcenter-restore-disk-stop",
                "status": "queued",
                "task_type": "restore",
                "hypervisor_id": "hv-vc",
                "resource_type": "disk",
                "resource_external_id": "vm-uuid-1-disk-1-disk-uuid-1",
                "parameters": {
                    "manifest_path": str(manifest_path),
                    "point_id": "point-disk-stop",
                    "tool_path": EXISTING_TOOL_PATH,
                },
            }

            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}):
                with patch(
                    "python.srv.plugins.vcenter.vcenter_restore.run_capped", side_effect=fake_run
                ):
                    return run_task(task)

    def test_a_stopped_disk_restore_removes_the_disk_it_created(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            raise ProcessCancelled("cancellation requested")

        result = self._run_stopped_disk_restore(fake_run)

        self.assertEqual(result["status"], "stopped")
        self.assertEqual(len(FakeVCenterNode.created_managed_disks), 1)
        created_path = str(FakeVCenterNode.created_managed_disks[0]["disk_path"])
        self.assertEqual(FakeVCenterNode.deleted_managed_disks, [created_path])
        self.assertEqual(
            [entry["datastore_path"] for entry in FakeVCenterNode.detached_disks], [created_path]
        )

    def test_a_failed_disk_restore_removes_the_disk_it_created(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            return FakeCompletedProcess(returncode=9, stderr="restore failed")

        result = self._run_stopped_disk_restore(fake_run)

        self.assertEqual(result["status"], "failed")
        created_path = str(FakeVCenterNode.created_managed_disks[0]["disk_path"])
        self.assertEqual(FakeVCenterNode.deleted_managed_disks, [created_path])


    def test_a_stop_arriving_after_the_data_is_complete_keeps_the_backup(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            self._write_abr_artifacts(command)
            return FakeCompletedProcess(returncode=0, stdout="ok")

        def stop_once_the_snapshot_is_being_removed(update: dict) -> None:
            if str(update.get("message") or "").startswith("Removing snapshot"):
                raise TaskStopRequested("Session stop requested")

        result, leftovers = self._run_stopped_backup(fake_run, stop_once_the_snapshot_is_being_removed)

        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["result"]["stop_requested_after_completion"])
        self.assertTrue(leftovers, "the completed backup must survive the late stop")
        self.assertEqual(self.removed_backup_names, [])

    def test_a_backup_kept_after_a_late_stop_says_so_on_the_session(self) -> None:
        from python.srv.services.backup_catalog import register_backup_from_completed_task

        task = {
            "id": "task-late-stop",
            "task_type": "backup",
            "status": "completed",
            "result": {"stop_requested_after_completion": True},
        }
        register_backup_from_completed_task(task)

        self.assertTrue(
            any("was kept" in str(w.get("message")) for w in task.get("warnings") or []),
            f"expected a session warning, got: {task.get('warnings')}",
        )


    def test_a_stop_landing_after_the_last_progress_report_is_still_recorded(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            self._write_abr_artifacts(command)
            return FakeCompletedProcess(returncode=0, stdout="ok")

        TASKS["task-vcenter-stop"] = {"id": "task-vcenter-stop", "cancel_requested": True}
        self.addCleanup(TASKS.clear)

        result, leftovers = self._run_stopped_backup(fake_run)

        self.assertEqual(result["status"], "completed")
        self.assertTrue(
            result["result"]["stop_requested_after_completion"],
            "a stop nobody reported through progress must still reach the session",
        )
        self.assertTrue(leftovers)


    def test_a_stop_that_object_lock_blocks_names_what_it_left_behind(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            self._write_abr_artifacts(command)
            raise ProcessCancelled("cancellation requested")

        self._register_vcenter_stand()
        fake_module = types.SimpleNamespace(VCenterNode=FakeVCenterNode)

        with tempfile.TemporaryDirectory() as temp_dir:
            task = {
                "id": "task-vcenter-stop-locked",
                "status": "queued",
                "task_type": "backup",
                "hypervisor_id": "hv-vc",
                "resource_type": "virtual_machine",
                "resource_external_id": "vm-uuid-1",
                "parameters": {"destination_dir": temp_dir, "tool_path": EXISTING_TOOL_PATH},
            }
            with patch.dict(sys.modules, {"python.srv.plugins.vcenter.vcenter": fake_module}), patch(
                "python.srv.plugins.vcenter.vcenter_backup.run_capped", side_effect=fake_run
            ), patch(
                "python.srv.plugins.vcenter.vcenter_backup.remove_disk_tool_backup",
                side_effect=StorageToolError("object is locked"),
            ), patch(
                "python.srv.plugins.vcenter.vcenter_backup.read_storage_backup_info",
                return_value={"name": "01-demo-vm.vmdk"},
            ):
                result = run_task(task)

        self.assertEqual(result["status"], "stopped")
        message = result["result"]["message"]
        self.assertIn("Object Lock", message)
        self.assertIn("01-demo-vm.vmdk", message)

    def test_an_ordinary_stop_still_reports_only_the_stop(self) -> None:
        def fake_run(command: list[str], **kwargs) -> FakeCompletedProcess:
            self._write_abr_artifacts(command)
            raise ProcessCancelled("cancellation requested")

        result, _ = self._run_stopped_backup(fake_run)

        self.assertEqual(result["result"]["message"], "Session stop requested")


class TaskPoolProgressReportingTests(unittest.TestCase):
    def setUp(self) -> None:
        TASKS.clear()

    def tearDown(self) -> None:
        TASKS.clear()

    def test_message_is_logged_even_when_a_stop_was_already_requested(self) -> None:
        from python.srv.core.task_pool import TaskProcessPool

        TASKS["task-1"] = {"id": "task-1", "cancel_requested": True, "logs": []}
        pool = TaskProcessPool(worker_count=1)

        with self.assertRaises(TaskStopRequested):
            pool._report_progress("task-1", {"stage": "cleanup", "message": "Removing snapshot demo-vm-snapshot"})

        logs = TASKS["task-1"]["logs"]
        self.assertTrue(
            any("Removing snapshot" in str(entry.get("message")) for entry in logs),
            f"expected the progress message to be logged before raising, got: {logs}",
        )

    def test_a_progress_warning_is_logged_as_a_warning_and_kept_on_the_session(self) -> None:
        from python.srv.core.task_pool import TaskProcessPool

        TASKS["task-1"] = {"id": "task-1", "status": "running", "logs": []}
        pool = TaskProcessPool(worker_count=1)
        warning = {"message": "Skipped disk [ds] vm/extra.vmdk", "datastore_path": "[ds] vm/extra.vmdk"}

        pool._report_progress("task-1", {"stage": "prepare", "message": warning["message"], "warning": warning})
        pool._report_progress("task-1", {"stage": "transfer", "message": "Backing up disk 1/1"})

        task = TASKS["task-1"]
        self.assertEqual(task["warnings"], [warning])
        self.assertEqual(
            [(entry["level"], entry["message"]) for entry in task["logs"]],
            [("warn", warning["message"]), ("info", "Backing up disk 1/1")],
        )
        self.assertNotIn("warning", task["result"])

    def test_an_access_lock_record_lives_on_the_task_and_not_in_its_result(self) -> None:
        from python.srv.core.task_pool import TaskProcessPool

        TASKS["task-1"] = {"id": "task-1", "status": "running", "logs": []}
        pool = TaskProcessPool(worker_count=1)
        lock = {"vm_name": "demo-vm", "vm_moref": "vm-123"}

        pool._report_progress("task-1", {"log_entry": False, "access_lock": lock})
        self.assertEqual(TASKS["task-1"]["access_lock"], lock)
        self.assertNotIn("access_lock", TASKS["task-1"]["result"])
        self.assertEqual(TASKS["task-1"]["logs"], [])

        pool._report_progress("task-1", {"stage": "transfer", "message": "Backing up disk 1/1"})
        self.assertEqual(TASKS["task-1"]["access_lock"], lock)

        pool._report_progress("task-1", {"log_entry": False, "access_lock": None})
        self.assertIn("access_lock", TASKS["task-1"])
        self.assertIsNone(TASKS["task-1"]["access_lock"])

    def test_status_is_not_reset_to_running_once_a_stop_was_requested(self) -> None:
        from python.srv.core.task_pool import TaskProcessPool

        TASKS["task-1"] = {"id": "task-1", "cancel_requested": True, "status": "stopping", "logs": []}
        pool = TaskProcessPool(worker_count=1)

        with self.assertRaises(TaskStopRequested):
            pool._report_progress("task-1", {"stage": "cleanup", "message": "Removing snapshot demo-vm-snapshot"})

        self.assertEqual(TASKS["task-1"]["status"], "stopping")


if __name__ == "__main__":
    unittest.main()
