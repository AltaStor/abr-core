# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import REPOSITORIES
from python.srv.core.storage_tool import DiskToolCorruptBackup, verify_disk_tool_backup
from python.srv.core.subprocess_util import CompletedProcess
from python.srv.services.engine import chain_verify

S3_REPOSITORY = {
    "id": "repo-s3",
    "type": "s3",
    "bucket": "backups-bucket",
    "prefix": "site-a",
    "region": "us-east-1",
    "endpoint_url": "http://s3.example.test:9000",
    "access_key": "placeholder-access",
    "secret_key": "placeholder-secret",
}
FOLDER = "site-a/job-1/vm-1/task-1"
NAME = "01-vm-1-1.vhdx"
KEY = f"{FOLDER}/{NAME}.abrd"
NO_KEY = "Error Getting object: The specified key does not exist."
FLUSH = "Error Getting object: Failed to flush response stream (eof: 0, bad: 1)"


def tool_output(reasons: list[list[str]]) -> str:
    lines = []
    for index, reason in enumerate(reasons):
        lines.extend(reason)
        lines.append(f"Error: data range {index} at offset {index * 16777216} (4096 bytes) is corrupt")
    return "\n".join(lines)


def corrupt_result(corrupt: int, ranges: int) -> str:
    return json.dumps(
        {
            "command": "verify",
            "status": "error",
            "intact": False,
            "data_ranges": ranges,
            "corrupt_ranges": corrupt,
            "error": f"backup is corrupt: {corrupt} of {ranges} data ranges failed verification",
        }
    )


def unread(reason: str) -> list[str]:
    return [reason, "Failed to read from data file!"]


class MissingDataObjectTests(unittest.TestCase):
    def verify(self, stderr: str, *, corrupt: int = 3, ranges: int = 3, repository: dict | None = None, key: str = "") -> DiskToolCorruptBackup:
        with tempfile.NamedTemporaryFile(suffix=".sh") as launcher, patch(
            "python.srv.core.storage_tool.default_disk_tool_path", return_value=Path(launcher.name)
        ), patch(
            "python.srv.core.storage_tool.run_capped",
            return_value=CompletedProcess(args=[], returncode=1, stdout=corrupt_result(corrupt, ranges), stderr=stderr),
        ), self.assertRaises(DiskToolCorruptBackup) as caught:
            verify_disk_tool_backup(repository or S3_REPOSITORY, FOLDER, NAME, encryption_key=key)
        return caught.exception

    def test_a_deleted_data_object_is_named_as_missing_in_one_line(self) -> None:
        damage = self.verify(tool_output([unread(NO_KEY), unread(FLUSH), unread(NO_KEY)]))

        self.assertEqual(
            str(damage),
            f"The data object '{KEY}' is missing from bucket 'backups-bucket': S3 answers that the key does not exist, "
            "so none of its 3 data ranges can be read",
        )
        self.assertEqual((damage.corrupt_ranges, damage.data_ranges), (3, 3))
        self.assertTrue(damage.unread_object)

    def test_a_data_object_none_of_whose_ranges_can_be_read_is_named_with_the_answers_of_s3(self) -> None:
        damage = self.verify(tool_output([unread(FLUSH), unread(FLUSH)]), corrupt=2, ranges=2)

        self.assertEqual(
            str(damage),
            f"The data object '{KEY}' in bucket 'backups-bucket' cannot be read: none of its 2 data ranges could be read "
            "(Failed to flush response stream (eof: 0, bad: 1))",
        )
        self.assertNotIn("corrupt", str(damage))

    def test_a_checksum_mismatch_in_one_range_stays_a_report_of_corrupt_ranges(self) -> None:
        output = tool_output([unread(NO_KEY), ["CRC32C mismatch for restored chunk 1!"], unread(NO_KEY)])

        self.assertEqual(str(self.verify(output)), output)

    def test_ranges_that_could_be_read_leave_the_report_as_it_was(self) -> None:
        output = tool_output([unread(NO_KEY), unread(NO_KEY)])

        self.assertEqual(str(self.verify(output, corrupt=2, ranges=3)), output)

    def test_a_local_repository_keeps_the_tool_report(self) -> None:
        output = tool_output([unread(NO_KEY)])

        self.assertEqual(str(self.verify(output, corrupt=1, ranges=1, repository={"type": "local", "path": "/repo"})), output)

    def test_an_encrypted_backup_whose_data_object_is_gone_is_named_without_the_failed_key_check(self) -> None:
        key_check = CompletedProcess(
            args=[],
            returncode=1,
            stdout=json.dumps({"command": "verify", "status": "error", "error": f"the key does not decrypt backup '{NAME}'"}),
            stderr="\n".join([*unread(NO_KEY), f"Error: the key does not decrypt backup '{NAME}'"]),
        )
        without_key = CompletedProcess(args=[], returncode=1, stdout=corrupt_result(2, 2), stderr=tool_output([unread(FLUSH), unread(NO_KEY)]))
        results = iter([key_check, without_key])
        with tempfile.NamedTemporaryFile(suffix=".sh") as launcher, patch(
            "python.srv.core.storage_tool.default_disk_tool_path", return_value=Path(launcher.name)
        ), patch("python.srv.core.storage_tool.run_capped", side_effect=lambda *a, **k: next(results)), self.assertRaises(
            DiskToolCorruptBackup
        ) as caught:
            verify_disk_tool_backup(S3_REPOSITORY, FOLDER, NAME, encryption_key="placeholder-key-123")

        self.assertTrue(caught.exception.unread_object)
        self.assertEqual(len(str(caught.exception).splitlines()), 1)
        self.assertIn(f"The data object '{KEY}' is missing", str(caught.exception))
        self.assertNotIn("decrypt", str(caught.exception))

    def test_a_report_cut_to_its_tail_still_names_the_missing_object(self) -> None:
        output = tool_output([unread(NO_KEY)] * 5)
        cut = output[output.index("Failed to read from data file!"):]

        damage = self.verify(cut, corrupt=9000, ranges=9000)

        self.assertIn(f"The data object '{KEY}' is missing", str(damage))
        self.assertIn("9000 data ranges", str(damage))

    def test_a_single_range_answered_only_with_a_stream_error_is_named_as_unreadable(self) -> None:
        damage = self.verify(tool_output([unread(FLUSH)]), corrupt=1, ranges=1)

        self.assertTrue(damage.unread_object)
        self.assertIn(f"The data object '{KEY}' in bucket 'backups-bucket' cannot be read", str(damage))

    def test_without_a_folder_the_key_is_under_the_repository_prefix(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".sh") as launcher, patch(
            "python.srv.core.storage_tool.default_disk_tool_path", return_value=Path(launcher.name)
        ), patch(
            "python.srv.core.storage_tool.run_capped",
            return_value=CompletedProcess(args=[], returncode=1, stdout=corrupt_result(1, 1), stderr=tool_output([unread(NO_KEY)])),
        ), self.assertRaises(DiskToolCorruptBackup) as caught:
            verify_disk_tool_backup(S3_REPOSITORY, None, NAME)

        self.assertIn(f"The data object 'site-a/{NAME}.abrd' is missing", str(caught.exception))

    def test_a_report_of_corrupt_ranges_is_not_flagged_as_an_unread_object(self) -> None:
        damage = self.verify(tool_output([["CRC32C mismatch for restored chunk 0!"]]), corrupt=1, ranges=1)

        self.assertFalse(damage.unread_object)


class VerifyArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        REPOSITORIES.clear()
        REPOSITORIES["repo-s3"] = dict(S3_REPOSITORY)
        self.addCleanup(REPOSITORIES.clear)

    def test_the_disk_is_reported_damaged_with_the_missing_object_named(self) -> None:
        stderr = tool_output([unread(NO_KEY), unread(FLUSH)])
        with tempfile.NamedTemporaryFile(suffix=".sh") as launcher, patch(
            "python.srv.core.storage_tool.default_disk_tool_path", return_value=Path(launcher.name)
        ), patch.object(chain_verify, "list_disk_tool_backups", return_value={NAME}), patch(
            "python.srv.core.storage_tool.run_capped",
            return_value=CompletedProcess(args=[], returncode=1, stdout=corrupt_result(2, 2), stderr=stderr),
        ):
            result = chain_verify._verify_disk_artifact(
                {"id": "point-1", "repository_id": "repo-s3"},
                {"disk_key": 1, "abr_backup_name": NAME, "abr_path": FOLDER, "repository_id": "repo-s3"},
            )

        self.assertEqual(result["status"], "corrupt")
        self.assertEqual((result["corrupt_ranges"], result["data_ranges"]), (2, 2))
        self.assertEqual(len(result["message"].splitlines()), 1)
        self.assertIn(KEY, result["message"])
        self.assertIn("is missing", result["message"])


if __name__ == "__main__":
    unittest.main()
