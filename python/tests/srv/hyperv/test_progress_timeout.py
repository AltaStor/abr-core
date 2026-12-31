# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A disk may take as long as it needs while abr-vhdx-tool reports progress, and a silent tool is stopped."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import requests
from pypsrp.complex_objects import PSInvocationState
from pypsrp.exceptions import WSManFaultError

from python.srv.core.progress_limits import progress_timeout_seconds
from python.srv.core.task_executor import TaskStopRequested
from python.srv.plugins.hyperv import hyperv, hyperv_backup, hyperv_replica, hyperv_restore, vhdx_tool
from python.srv.plugins.hyperv.hyperv import DiskToolStalledError, HyperVError, HyperVNode
from python.tests.srv.hyperv.test_parallel_disks import _disk

LIMIT = 900
DONE = ['{"command": "backup", "status": "ok"}', "ABR_TOOL_EXIT=0"]
LOST = requests.ConnectionError("[Errno 111] Connection refused")


class _Shell:
    """Plays (seconds, what happens) steps: a line the tool prints, a list of lines, None for silence, or an error."""

    def __init__(self, steps) -> None:
        self.steps = list(steps)
        self.now = 0.0
        self.state = PSInvocationState.NOT_STARTED
        self.output: list[str] = []
        self.had_errors = False
        self.stopped = False
        self.stop_error: Exception | None = None

    def add_script(self, script) -> None:
        pass

    def add_parameters(self, parameters) -> None:
        pass

    def begin_invoke(self) -> None:
        self.state = PSInvocationState.RUNNING

    def poll_invoke(self, timeout=None) -> None:
        seconds, happens = self.steps.pop(0)
        self.now += seconds
        if isinstance(happens, BaseException):
            raise happens
        self.output.extend([happens] if isinstance(happens, str) else happens or [])
        if not self.steps:
            self.state = PSInvocationState.COMPLETED

    def stop(self) -> None:
        self.stopped = True
        if self.stop_error is not None:
            raise self.stop_error


class ProgressTimeoutTests(unittest.TestCase):
    def _run(self, steps, *, stop_error=None, **limits):
        self.shell = _Shell(steps)
        self.shell.stop_error = stop_error
        self.ended: list[int | None] = []
        node = HyperVNode.__new__(HyperVNode)
        transport = SimpleNamespace(server="hv.example.test", port=5985, ssl=False, encryption=object())
        client = SimpleNamespace(wsman=SimpleNamespace(transport=transport))
        pool = SimpleNamespace(connection=client.wsman, open=lambda: None, close=lambda: None)
        with (
            patch.object(HyperVNode, "ensure_disk_tool", return_value=r"C:\tool\abr-vhdx-tool.exe"),
            patch.object(HyperVNode, "_client_for", return_value=client),
            patch.object(HyperVNode, "_bundle_folder", return_value=None),
            patch.object(HyperVNode, "_end_tool", side_effect=lambda _node, process: self.ended.append(process)),
            patch("pypsrp.powershell.RunspacePool", return_value=pool),
            patch("pypsrp.powershell.PowerShell", return_value=self.shell),
            patch.object(hyperv, "reconnect_seconds", return_value=5000),
            patch.object(hyperv.time, "sleep"),
            patch.object(hyperv.time, "monotonic", side_effect=lambda: self.shell.now),
        ):
            return node.run_disk_tool("HV-NODE-02", ["backup", "--json"], **(limits or {"progress_timeout": LIMIT}))

    def test_a_slow_disk_that_moves_on_is_never_stopped(self) -> None:
        percents = [(800, f"{percent}%") for percent in range(100)]

        run = self._run([*percents, (800, DONE)])

        self.assertEqual(run["exit_code"], 0)
        self.assertGreater(self.shell.now, 20 * 3600)

    def test_a_silent_tool_is_stopped_and_the_error_says_how_far_it_got(self) -> None:
        silence = [(100, None)] * 20

        with self.assertRaises(DiskToolStalledError) as caught:
            self._run([(700, ["ABR_TOOL_HOST=4711", "76%"]), (700, "77%"), *silence])

        self.assertTrue(self.shell.stopped)
        self.assertEqual(self.ended, [4711])
        self.assertEqual(self.shell.now, 1400 + 1000)
        self.assertEqual(
            str(caught.exception),
            "abr-vhdx-tool on HV-NODE-02 made no progress for 1000 s with the disk 77% done, so it was stopped",
        )

    def test_a_tool_that_never_said_anything_is_stopped_too(self) -> None:
        with self.assertRaises(DiskToolStalledError) as caught:
            self._run([(100, None)] * 20)

        self.assertIn("made no progress for 1000 s, so it was stopped", str(caught.exception))

    def test_a_host_that_answers_the_stop_too_late_does_not_hide_the_silent_tool(self) -> None:
        late = WSManFaultError(2150858793, "HV-NODE-02", "the operation timed out", None, None, None)

        with self.assertRaisesRegex(DiskToolStalledError, "made no progress for 1000 s with the disk 14% done"):
            self._run([(10, ["ABR_TOOL_HOST=4711", "14%"]), *[(100, None)] * 20], stop_error=late, progress_timeout=LIMIT)

        self.assertEqual(self.ended, [4711])

    def test_a_stop_that_the_progress_report_raises_ends_the_tool_too(self) -> None:
        def report(percent: int) -> None:
            if percent == 20:
                raise TaskStopRequested("Session stop requested")

        with self.assertRaises(TaskStopRequested):
            self._run([(1, ["ABR_TOOL_HOST=4711", "10%"]), (1, "20%"), (1, "30%"), (1, DONE)], on_progress=report)

        self.assertTrue(self.shell.stopped)
        self.assertEqual(self.ended, [4711])

    def test_the_time_without_a_connection_to_the_host_does_not_count(self) -> None:
        outage = [(400, LOST)] * 4

        run = self._run([(100, "10%"), (800, None), *outage, (10, None), (800, "11%"), (10, DONE)])

        self.assertEqual(run["exit_code"], 0)

    def test_windows_filling_a_new_fixed_disk_counts_as_progress(self) -> None:
        filling = [(800, rf"Allocating 'D:\vm\disk.vhdx': {percent}% done") for percent in (26, 55, 99)]

        run = self._run([*filling, (800, "0%"), (800, DONE)])

        self.assertEqual(run["exit_code"], 0)

    def test_a_limit_for_the_whole_run_still_ends_it(self) -> None:
        with self.assertRaisesRegex(HyperVError, "did not finish within 120s"):
            self._run([(50, f"{percent}%") for percent in range(9)], timeout=120)


GIB = 1024**3


class DiskProgressTimeoutTests(unittest.TestCase):
    def test_the_configured_time_is_kept_for_disks_whose_percent_fits_into_it(self) -> None:
        self.assertEqual([progress_timeout_seconds(900, size * GIB) for size in (1, 5, 80)], [900, 900, 900])

    def test_a_large_disk_gets_the_time_one_percent_takes_at_1_mb_per_second(self) -> None:
        self.assertEqual(progress_timeout_seconds(900, 1000 * GIB), 10240)

    def test_an_unknown_size_keeps_the_configured_time(self) -> None:
        self.assertEqual(progress_timeout_seconds(900, 0), 900)


class _SilentNode:
    def __init__(self) -> None:
        self.limits: list[dict] = []

    def run_disk_tool(self, node, args, **kwargs):
        self.limits.append({name: kwargs.get(name) for name in ("timeout", "progress_timeout")})
        raise DiskToolStalledError(node, 900, 77)


class StalledDiskMessageTests(unittest.TestCase):
    STALLED = "abr-vhdx-tool on NODE-A made no progress for 900 s with the disk 77% done, so it was stopped. "
    ADVICE = (
        "Check repository NAS, the network between it and NODE-A, and the storage of the VM. If they are only slow, "
        "raise BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS"
    )

    def test_a_backup_names_the_disk_and_the_repository(self) -> None:
        node = _SilentNode()
        disk = {**_disk("SCSI 0:0", r"C:\VMs\vm\disk0.avhdx"), "capacity_bytes": 1000 * GIB}

        with patch.object(hyperv_backup, "cancel_requested", return_value=False), self.assertRaises(hyperv_backup.HyperVBackupError) as caught:
            hyperv_backup._back_up_disks(
                node,
                "NODE-A",
                [disk],
                task_id="task-1",
                vm_name="vm",
                incremental=False,
                change_ids={},
                storage_args=["--mode", "file"],
                storage_env={},
                repository={"id": "repo-1", "name": "NAS", "type": "local", "path": "/nowhere"},
                abr_path="vm/task-1",
                repository_label="NAS",
                compression_level=3,
                encryption_key="",
                tool_timeout_seconds=900,
                written_backup_names=[],
                progress_callback=None,
            )

        self.assertEqual(str(caught.exception), f"Backing up disk SCSI 0:0 of vm failed: {self.STALLED}{self.ADVICE}")
        self.assertEqual(node.limits, [{"timeout": None, "progress_timeout": 10240}])

    def test_a_restore_names_the_disk_and_the_repository(self) -> None:
        node = _SilentNode()

        with patch.object(vhdx_tool, "storage_invocation", return_value=(["--path", "/repo"], {})), self.assertRaises(hyperv_restore.HyperVRestoreError) as caught:
            hyperv_restore._restore_disk_layers(
                node,
                "NODE-A",
                [{"abr_path": "/repo/s0", "abr_backup_name": "01-disk.vhdx"}],
                r"D:\vm\disk.vhdx",
                repository={"type": "s3", "name": "NAS"},
                encryption_key="",
                task_id="task-1",
                slot="SCSI 0:0",
                vm_name="vm",
                label="Restoring disk 1/1",
                meter=hyperv_restore.disk_lanes.DisksProgress(lambda *_args, **_extra: None, base=12, span=70, count=1),
                index=1,
                progress_timeout=900,
                progress_callback=None,
            )

        self.assertEqual(str(caught.exception), f"Restoring disk SCSI 0:0 from 01-disk.vhdx failed: {self.STALLED}{self.ADVICE}")
        self.assertEqual(node.limits, [{"timeout": None, "progress_timeout": 900}])

    def test_an_update_of_a_replica_names_the_disk_and_the_repository(self) -> None:
        node = _SilentNode()

        with patch.object(vhdx_tool, "storage_invocation", return_value=(["--path", "/repo"], {})), self.assertRaises(hyperv_replica.HyperVReplicaError) as caught:
            hyperv_replica.write_increments(
                node,
                {"host": "NODE-A", "name": "vm_replica"},
                {"slot": "SCSI 0:0", "path": r"D:\vm\disk.avhdx", "size_bytes": 1000 * 1024**3},
                [{"abr_path": "/repo/s0", "abr_backup_name": "01-disk.vhdx"}],
                {"type": "s3", "name": "NAS"},
                "",
                report=lambda _percent, _block: None,
                should_cancel=lambda: False,
                timeout_seconds=None,
            )

        self.assertEqual(str(caught.exception), f"Updating disk SCSI 0:0 of vm_replica from 01-disk.vhdx failed: {self.STALLED}{self.ADVICE}")
        self.assertEqual(node.limits, [{"timeout": None, "progress_timeout": 10240}])


if __name__ == "__main__":
    unittest.main()
