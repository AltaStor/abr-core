# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.core import storage_tool
from python.srv.core.storage_tool import MetadataNotFound, StorageToolError
from python.srv.core.subprocess_util import CompletedProcess

S3 = {
    "type": "s3",
    "s3": {"bucket": "abr", "prefix": "lab", "endpoint_url": "http://minio:9000", "access_key": "AK", "secret_key": "SECRET"},
}
LOCAL = {"type": "local", "path": "/srv/repo"}


class MetadataOnStandardInputTests(unittest.TestCase):
    def test_the_blob_follows_the_secrets_on_standard_input(self) -> None:
        seen: dict[str, Any] = {}

        def run(argv: list[str], **kwargs: Any) -> CompletedProcess:
            seen["argv"], seen["stdin"] = argv, kwargs.get("stdin_text")
            return CompletedProcess(argv, 0, "", "")

        with patch.object(storage_tool, "run_capped", side_effect=run), patch.object(
            storage_tool, "default_disk_tool_path"
        ) as tool:
            tool.return_value.expanduser.return_value.is_file.return_value = True
            storage_tool.save_metadata(S3, "lab/job/vm/t1", "manifest", '{"point_id": "p1"}')

        self.assertNotIn("SECRET", " ".join(seen["argv"]))
        self.assertNotIn("--source", seen["argv"])
        self.assertIn("--stdin-keys", seen["argv"])
        self.assertEqual(seen["stdin"], 'secret-key=SECRET\n\n{"point_id": "p1"}')

    def test_without_secrets_the_blob_is_all_of_standard_input(self) -> None:
        argv, pairs = storage_tool.split_disk_tool_secrets(["meta_save", *storage_tool.disk_tool_storage_args(LOCAL)])
        seen: dict[str, Any] = {}

        def run(command: list[str], **kwargs: Any) -> CompletedProcess:
            seen["stdin"] = kwargs.get("stdin_text")
            return CompletedProcess(command, 0, "", "")

        storage_tool.run_disk_tool_process(run, argv, input_text="{}")

        self.assertEqual((pairs, seen["stdin"]), ([], "{}"))


class LoadingMetadataTests(unittest.TestCase):
    def failure(self, document: dict | None) -> StorageToolError:
        error = StorageToolError("Error: no metadata")
        error.result_stdout = json.dumps(document) if document else ""
        return error

    def test_a_missing_blob_is_not_found_and_an_unreadable_one_is_an_error(self) -> None:
        missing = self.failure({"command": "meta_load", "status": "error", "not_found": True})
        unreadable = self.failure({"command": "meta_load", "status": "error", "error": "Permission denied"})
        with patch.object(storage_tool, "disk_tool_lists_metadata", return_value=True):
            with patch.object(storage_tool, "run_disk_tool", side_effect=missing), self.assertRaises(MetadataNotFound):
                storage_tool.load_metadata(LOCAL, "/srv/repo/t1", "manifest")
            with patch.object(storage_tool, "run_disk_tool", side_effect=unreadable), self.assertRaises(StorageToolError) as raised:
                storage_tool.load_metadata(LOCAL, "/srv/repo/t1", "manifest")
        self.assertNotIsInstance(raised.exception, MetadataNotFound)

    def test_a_tool_too_old_to_tell_them_apart_counts_any_failure_as_not_found(self) -> None:
        unreadable = self.failure(None)
        with patch.object(storage_tool, "disk_tool_lists_metadata", return_value=False), patch.object(
            storage_tool, "run_disk_tool", side_effect=unreadable
        ), self.assertRaises(MetadataNotFound):
            storage_tool.load_metadata(LOCAL, "/srv/repo/t1", "manifest")

    def test_the_blob_comes_from_the_json_result(self) -> None:
        document = {"command": "meta_load", "status": "ok", "metadata": '{"a": 1}'}
        completed = CompletedProcess([], 0, json.dumps(document), "")
        with patch.object(storage_tool, "run_disk_tool", return_value=completed) as run:
            self.assertEqual(storage_tool.load_metadata(LOCAL, "/srv/repo/t1", "manifest"), '{"a": 1}')
        self.assertEqual(run.call_args.args[0][:4], ["meta_load", "--json", "--name", "manifest"])


class RecursiveReadTests(unittest.TestCase):
    def tool_writes(self, entries: list[dict], count: int | None = None) -> Any:
        """A run of the tool that writes entries into its --target file and reports them."""

        def run(command: list[str], **_kwargs: Any) -> CompletedProcess:
            target = Path(command[command.index("--target") + 1])
            target.write_text("".join(f"{json.dumps(entry)}\n" for entry in entries), encoding="utf-8")
            document = {"command": command[0], "status": "ok", "count": len(entries) if count is None else count}
            return CompletedProcess(command, 0, f"100%\n{json.dumps(document)}", "")

        return patch.object(storage_tool, "run_disk_tool", side_effect=run)

    def test_each_folder_gets_its_blob_or_the_reason_it_has_none(self) -> None:
        entries = [
            {"name": "j/v/t1/manifest", "status": "ok", "metadata": '{"a": 1}'},
            {"name": "j/v/t2/manifest", "status": "not_found"},
            {"name": "manifest", "status": "error", "error": "Permission denied"},
        ]
        with self.tool_writes(entries) as run:
            blobs = storage_tool.load_metadata_tree(LOCAL, "/srv/repo", "manifest")

        self.assertEqual(blobs["j/v/t1"], '{"a": 1}')
        self.assertIsInstance(blobs["j/v/t2"], MetadataNotFound)
        self.assertNotIsInstance(blobs[""], MetadataNotFound)
        self.assertEqual(str(blobs[""]), "Permission denied")
        command = run.call_args.args[0]
        self.assertEqual(command[:5], ["meta_load", "--json", "--recursive", "--name", "manifest"])
        self.assertFalse(Path(command[command.index("--target") + 1]).exists())

    def test_the_info_of_each_backup_is_given_by_its_name(self) -> None:
        with self.tool_writes([{"name": "j/v/t1/scsi0", "status": "ok", "sectors": 8}]) as run:
            infos = storage_tool.read_backup_info_tree(S3, "lab")

        self.assertEqual(infos["j/v/t1/scsi0"]["sectors"], 8)
        self.assertEqual(run.call_args.args[0][:3], ["info", "--json", "--recursive"])

    def test_a_file_that_does_not_hold_every_entry_is_an_error(self) -> None:
        with self.tool_writes([{"name": "a", "status": "ok"}], count=2), self.assertRaises(StorageToolError):
            storage_tool.read_backup_info_tree(LOCAL, "/srv/repo")


class ListingNamesTests(unittest.TestCase):
    def test_backups_and_metadata_are_listed_recursively(self) -> None:
        document = {"command": "list", "status": "ok", "backups": ["j/v/t1/scsi0"], "metadata": ["j/v/t1/manifest", "repository"]}
        with patch.object(storage_tool, "disk_tool_lists_metadata", return_value=True), patch.object(
            storage_tool, "run_disk_tool", return_value=CompletedProcess([], 0, json.dumps(document), "")
        ) as run:
            backups, metadata = storage_tool.list_repository_names(S3, "lab")

        self.assertEqual((backups, metadata), (["j/v/t1/scsi0"], ["j/v/t1/manifest", "repository"]))
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["list", "--json", "--recursive", "--metadata"])
        self.assertEqual(run.call_args.kwargs["max_capture_bytes"], storage_tool.LISTING_CAPTURE_BYTES)

    def test_a_tool_that_cannot_list_metadata_is_refused(self) -> None:
        with patch.object(storage_tool, "disk_tool_lists_metadata", return_value=False), self.assertRaises(StorageToolError) as raised:
            storage_tool.list_repository_names(LOCAL)

        self.assertIn("too old", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
