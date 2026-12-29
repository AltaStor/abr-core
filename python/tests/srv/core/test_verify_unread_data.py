# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.storage_tool import (
    DiskToolCorruptBackup,
    DiskToolUnreadData,
    StorageToolError,
    verify_disk_tool_backup,
)
from python.srv.core.subprocess_util import CompletedProcess
from python.tests.srv.s3_keys import S3_KEYS

LOCAL = {"id": "repo-1", "type": "local", "path": "/repo"}
SMB = {"id": "repo-2", "type": "smb", "path": "/mnt/repo"}
S3 = {"id": "repo-3", "type": "s3", "bucket": "bucket", "s3": S3_KEYS}
FOLDER = "/repo/job-1/vm-1/task-1"
NAME = "01-disk.vhdx"
MISMATCH = ["CRC32C mismatch for restored chunk 0!"]


def read_failure(reason: str) -> list[str]:
    return [
        f"Error: reading 16777216 bytes at 4096 of '{FOLDER}/{NAME}.abrd' failed, after 0 bytes: {reason}",
        "Failed to read from data file!",
    ]


DOWN = read_failure("Host is down")
AGAIN = read_failure("Resource temporarily unavailable")
CUT_SHORT = read_failure("the file ends there")


def report(*ranges: list[str]) -> str:
    lines: list[str] = []
    for index, reason in enumerate(ranges):
        lines += [*reason, f"Error: data range {index} at offset {index * 16777216} (16777216 bytes) is corrupt"]
    return "\n".join(lines)


def ended(stderr: str, *, corrupt: int = 0, ranges: int = 8, **document) -> CompletedProcess:
    if corrupt:
        document = {"intact": False, "corrupt_ranges": corrupt, "data_ranges": ranges}
    return CompletedProcess(
        args=[], returncode=1, stdout=json.dumps({"command": "verify", "status": "error", **document}), stderr=stderr
    )


class UnreadDataTests(unittest.TestCase):
    def verify(self, *results: CompletedProcess, repository: dict | None = None, key: str = "") -> StorageToolError:
        answers = iter(results)
        with tempfile.NamedTemporaryFile(suffix=".sh") as launcher, patch(
            "python.srv.core.storage_tool.default_disk_tool_path", return_value=Path(launcher.name)
        ), patch("python.srv.core.storage_tool.run_capped", side_effect=lambda *a, **k: next(answers)), self.assertRaises(
            StorageToolError
        ) as caught:
            verify_disk_tool_backup(repository or SMB, FOLDER, NAME, encryption_key=key)
        return caught.exception

    def test_ranges_no_one_could_read_are_a_failed_check_that_names_the_read_errors(self) -> None:
        for repository in (LOCAL, SMB):
            with self.subTest(repository=repository["type"]):
                failure = self.verify(ended(report(DOWN, AGAIN, DOWN), corrupt=3), repository=repository)

                self.assertNotIsInstance(failure, DiskToolCorruptBackup)
                self.assertEqual(
                    str(failure),
                    f"The data file {NAME}.abrd in {FOLDER} was not checked in full: 3 of its 8 data ranges could not be "
                    "read (Host is down; Resource temporarily unavailable). Verify it again once the file server or the "
                    "disk that holds it reads the file",
                )

    def test_a_checksum_mismatch_stays_damage(self) -> None:
        output = report(MISMATCH, MISMATCH)
        failure = self.verify(ended(output, corrupt=2))
        self.assertIsInstance(failure, DiskToolCorruptBackup)
        self.assertEqual((str(failure), failure.corrupt_ranges, failure.data_ranges), (output, 2, 8))

    def test_a_data_file_that_ends_too_early_stays_damage(self) -> None:
        output = report(CUT_SHORT)
        failure = self.verify(ended(output, corrupt=1))
        self.assertIsInstance(failure, DiskToolCorruptBackup)
        self.assertEqual((str(failure), failure.corrupt_ranges), (output, 1))

    def test_a_read_failure_without_a_reason_stays_damage(self) -> None:
        self.assertIsInstance(
            self.verify(ended(report(["Failed to read from data file!"]), corrupt=1)), DiskToolCorruptBackup
        )

    def test_damage_among_unread_ranges_counts_only_the_damaged_ones(self) -> None:
        failure = self.verify(ended(report(DOWN, MISMATCH, DOWN), corrupt=3))
        self.assertIsInstance(failure, DiskToolCorruptBackup)
        self.assertEqual((failure.corrupt_ranges, failure.data_ranges), (1, 8))
        self.assertIn("CRC32C mismatch", str(failure))
        self.assertNotIn("reading 16777216 bytes", str(failure))
        self.assertEqual(
            str(failure).splitlines()[0], "Besides the damage, 2 of its 8 data ranges could not be read (Host is down)"
        )
        self.assertIn("data range 1 at offset", str(failure).splitlines()[-1])

    def test_a_report_cut_to_its_tail_is_judged_by_the_whole_ranges_in_it(self) -> None:
        output = report(DOWN, DOWN, DOWN)
        failure = self.verify(ended(output[output.index("Failed to read"):], corrupt=9000, ranges=9500))
        self.assertIsInstance(failure, DiskToolUnreadData)
        self.assertIn("at least 2 of its 9500 data ranges could not be read (Host is down)", str(failure))

    def test_an_encrypted_backup_that_cannot_be_read_is_not_said_to_have_another_key(self) -> None:
        refused = ended("\n".join([*DOWN, "Error: the key does not decrypt backup"]), error="the key does not decrypt backup")
        failure = self.verify(refused, ended(report(DOWN), corrupt=1), key="placeholder-key-123")
        self.assertIsInstance(failure, DiskToolUnreadData)
        self.assertNotIn("decrypt", str(failure))

    def test_a_wrong_key_is_still_named_when_the_data_cannot_be_read_afterwards(self) -> None:
        refused = ended("Error: the key does not decrypt backup", error="the key does not decrypt backup")
        failure = self.verify(refused, ended(report(DOWN), corrupt=1), key="placeholder-key-123")
        self.assertIn("the key does not decrypt backup", str(failure))

    def test_an_s3_repository_counts_a_range_it_cannot_read_as_before(self) -> None:
        output = report(["Error Getting object: timeout", "Failed to read from data file!"], MISMATCH)
        failure = self.verify(ended(output, corrupt=2), repository=S3)
        self.assertIsInstance(failure, DiskToolCorruptBackup)
        self.assertEqual((str(failure), failure.corrupt_ranges), (output, 2))


if __name__ == "__main__":
    unittest.main()
