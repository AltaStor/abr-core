# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core import storage_tool
from python.srv.core.mongo_db_wrapper import BACKUPS
from python.srv.core.storage_tool import StorageToolError, stalled_message, timed_out_message
from python.srv.core.subprocess_util import DataPathStalled
from python.srv.services import backup_copy, synthetic_full
from python.tests.srv.backup.test_synthetic_full import SyntheticFullRunTests
from python.tests.srv.jobs.test_backup_copy_texts import _CopyRun

PROGRESS = "\n".join(f"{percent}%" for percent in range(29))


class TimedOutMessageTests(unittest.TestCase):
    def test_progress_lines_become_how_far_the_disk_got(self) -> None:
        self.assertEqual(timed_out_message(60, PROGRESS), "backup tool timed out after 60s with the disk 28% done")

    def test_other_output_is_kept_without_the_progress(self) -> None:
        self.assertEqual(
            timed_out_message(60, f"{PROGRESS}\nwaiting for the repository lock"),
            "backup tool timed out after 60s with the disk 28% done: waiting for the repository lock",
        )

    def test_no_output_says_only_the_timeout(self) -> None:
        self.assertEqual(timed_out_message(60, ""), "backup tool timed out after 60s")

    def test_run_disk_tool_reports_a_timeout_that_way(self) -> None:
        tool = Path(self.enterContext(tempfile.TemporaryDirectory())) / "abr-vmdk-tool"
        tool.write_text("")
        expired = subprocess.TimeoutExpired(["abr-vmdk-tool"], 60, output="", stderr=PROGRESS)
        with patch.object(storage_tool, "run_disk_tool_process", side_effect=expired), self.assertLogs(storage_tool.logger, "WARNING"), self.assertRaises(StorageToolError) as caught:
            storage_tool.run_disk_tool(["copy"], tool_path=tool, timeout=60)

        self.assertEqual(str(caught.exception), "backup tool timed out after 60s with the disk 28% done")


class StalledMessageTests(unittest.TestCase):
    def test_progress_lines_become_how_far_the_disk_got(self) -> None:
        self.assertEqual(
            stalled_message(900.4, PROGRESS), "backup tool was stopped after moving no data for 900s with the disk 28% done"
        )

    def test_run_disk_tool_reports_a_stall_that_way(self) -> None:
        tool = Path(self.enterContext(tempfile.TemporaryDirectory())) / "abr-vmdk-tool"
        tool.write_text("")
        stalled = DataPathStalled(900, stdout=PROGRESS, stderr="reading the chain")
        with patch.object(storage_tool, "run_disk_tool_process", side_effect=stalled) as run, self.assertLogs(storage_tool.logger, "WARNING"), self.assertRaises(StorageToolError) as caught:
            storage_tool.run_disk_tool(["copy"], tool_path=tool, stall_seconds=900)

        self.assertEqual(run.call_args.kwargs["stall_seconds"], 900)
        self.assertEqual(
            str(caught.exception),
            "backup tool was stopped after moving no data for 900s with the disk 28% done: reading the chain",
        )


class SyntheticMergeTimeoutTests(SyntheticFullRunTests):
    def _merge_limits(self, **disk) -> dict:
        for point in BACKUPS.values():
            for entry in point["artifact"]["disks"]:
                entry.update(disk)
        task = self._task()
        task["parameters"]["tool_timeout_seconds"] = 60
        with patch.object(synthetic_full, "copy_disk_tool_chain", return_value={"raw_data_size": 1024, "stored_data_size": 512}) as copy_mock:
            synthetic_full.run_synthetic_full(task, progress_callback=lambda update: None)
        return copy_mock.call_args.kwargs

    def test_a_merge_may_take_any_time_while_data_moves(self) -> None:
        limits = self._merge_limits(capacity_gb=100)

        self.assertEqual(limits["stall_seconds"], 60)
        self.assertNotIn("timeout", limits)


class CopyDiskTimeoutTests(_CopyRun):
    def _copy_limits(self, **disk) -> dict:
        task = self.start()
        for point in BACKUPS.values():
            for entry in point["artifact"]["disks"]:
                entry.update(disk)
        task["parameters"]["tool_timeout_seconds"] = 60
        with (
            patch.object(backup_copy, "copy_disk_tool_chain", side_effect=StorageToolError("stop here")) as copy_mock,
            patch.object(backup_copy, "_free_bytes_at_start", return_value=None),
            self.assertRaises(backup_copy.BackupCopyError),
        ):
            backup_copy.run_backup_copy(task)
        return copy_mock.call_args.kwargs

    def test_a_copy_may_take_any_time_while_data_moves(self) -> None:
        limits = self._copy_limits(capacity_gb=100)

        self.assertEqual(limits["stall_seconds"], 60)
        self.assertNotIn("timeout", limits)


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    suite = unittest.TestSuite()
    for case in (TimedOutMessageTests, StalledMessageTests, SyntheticMergeTimeoutTests, CopyDiskTimeoutTests):
        suite.addTests(case(name) for name in vars(case) if name.startswith("test"))
    return suite

if __name__ == "__main__":
    unittest.main()
