# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""abr backup verify --quick: what it finds without reading the data, and what it leaves open."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from python.cli.commands import backup_commands
from python.srv.core import storage_tool
from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES, TASKS
from python.srv.core.storage_tool import (
    DiskToolCorruptBackup,
    StorageToolError,
    quick_verify_disk_tool_backup,
)
from python.srv.services import notification_detectors, session_manifests
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import chain_verify
from python.tests.srv.backup.test_verify_marks import _Catalog
from python.tests.srv.s3_keys import S3_KEYS

S3 = {"id": "repo-1", "name": "Bucket", "type": "s3", "metadata": {"s3": {"bucket": "backups", **S3_KEYS}}}


class ToolAnswerTests(unittest.TestCase):
    def ask(self, document: dict, *, fails: bool = False) -> str | None:
        answer = {"command": "verify", "status": "error" if fails else "ok", "quick": True, **document}
        failure = StorageToolError("exit status 1")
        failure.result_stdout = json.dumps(answer)
        completed = SimpleNamespace(stdout=json.dumps(answer), stderr="", returncode=0)
        with patch.object(storage_tool, "run_disk_tool", side_effect=failure if fails else [completed]) as run:
            try:
                return quick_verify_disk_tool_backup(S3, "vm-1/t", "01-disk", encryption_key="placeholder-key-123")
            finally:
                self.command = run.call_args.args[0]

    def test_data_that_was_compared_leaves_nothing_open(self) -> None:
        self.assertIsNone(self.ask({"data_file": "matches"}))
        self.assertEqual(self.command[:4], ["verify", "--quick", "--name", "01-disk"])
        self.assertIn("--key", self.command)

    def test_storage_without_a_checksum_is_no_error_and_says_why(self) -> None:
        self.assertEqual(self.ask({"data_file": "not_checked", "reason": "no checksum"}), "no checksum")

    def test_other_data_in_the_place_of_the_right_one_is_damage(self) -> None:
        with self.assertRaises(DiskToolCorruptBackup) as caught:
            self.ask({"data_file": "differs", "error": "the data is not the data it was made with"}, fails=True)
        self.assertIn("is not the data it was made with", str(caught.exception))

    def test_a_check_that_could_not_be_made_is_a_plain_failure(self) -> None:
        with self.assertRaises(StorageToolError) as caught:
            self.ask({"error": "access denied"}, fails=True)
        self.assertNotIsInstance(caught.exception, DiskToolCorruptBackup)


class ChainTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        REPOSITORIES["repo-1"] = S3
        self.enterContext(patch.object(session_manifests, "manifest_findings", side_effect=lambda _points: ([], [])))
        self.enterContext(patch.object(chain_verify, "list_disk_tool_backups", return_value={"01-disk.vmdk"}))
        self.enterContext(patch.object(chain_verify, "disk_tool_verifies_quickly", return_value=True))
        self.enterContext(patch.object(notification_detectors, "verify_finished"))
        self.full = self.enterContext(patch.object(chain_verify, "verify_disk_tool_backup"))
        self.answers: dict[str, object] = {}
        self.enterContext(patch.object(chain_verify, "quick_verify_disk_tool_backup", side_effect=self.answer))
        self.chain()
        self.chain_id = str(BACKUPS["full-a"]["chain_id"])

    def answer(self, _repository: dict, folder: str, _name: str, **_: object) -> str | None:
        found = self.answers.get(folder.rpartition("/")[2])
        if isinstance(found, Exception):
            raise found
        return found

    def check(self, *, quick: bool = True) -> dict:
        return chain_verify.verify_backup_chain_request(self.chain_id, quick=quick)

    def test_it_reads_no_data_and_says_what_it_does_not_tell(self) -> None:
        report = self.check()

        self.assertEqual((report["result"], report["quick"], report["data_not_compared"]), ("valid", True, []))
        self.full.assert_not_called()
        message = TASKS[report["session_id"]]["result"]["message"]
        self.assertIn("the storage was given the right data for 6 of them", message)
        self.assertIn("whether the storage still holds it intact is not known", message)

    def test_data_that_was_not_compared_is_listed_and_is_no_error(self) -> None:
        self.answers["inc-b1"] = "the storage keeps no checksum"

        report = self.check()

        self.assertEqual(report["result"], "valid")
        self.assertEqual(
            [(item["point_id"], item["message"]) for item in report["data_not_compared"]],
            [("inc-b1", "the storage keeps no checksum")],
        )

    def test_a_data_object_replaced_by_another_marks_the_point_and_what_builds_on_it(self) -> None:
        self.answers["inc-b2"] = DiskToolCorruptBackup("other data", corrupt_ranges=0, data_ranges=0)

        report = self.check()

        self.assertEqual(report["result"], "invalid")
        self.assertEqual(
            [BACKUPS[point]["status"] for point in ("inc-b1", "inc-b2", "inc-b3")], ["available", "corrupt", "corrupt"]
        )

    def test_it_clears_no_mark_and_a_verify_that_reads_the_data_does(self) -> None:
        self.mark_corrupt = DiskToolCorruptBackup("1 of 16 data ranges", corrupt_ranges=1, data_ranges=16)
        self.full.side_effect = lambda _repository, folder, *_args, **_kwargs: (
            self._raise() if folder.endswith("inc-b2") else None
        )
        self.check(quick=False)
        self.assertEqual(BACKUPS["inc-b2"]["status"], "corrupt")

        self.assertEqual(self.check()["errors"], [])
        self.assertEqual([BACKUPS[point]["status"] for point in ("inc-b2", "inc-b3")], ["corrupt", "corrupt"])

        self.full.side_effect = None
        self.check(quick=False)
        self.assertEqual([BACKUPS[point]["status"] for point in ("inc-b2", "inc-b3")], ["available", "available"])

    def _raise(self) -> None:
        raise self.mark_corrupt

    def test_a_disk_tool_that_cannot_do_it_is_named(self) -> None:
        with patch.object(chain_verify, "disk_tool_verifies_quickly", return_value=False), self.assertRaises(
            ApiError
        ) as raised:
            self.check()

        self.assertEqual((raised.exception.status_code, raised.exception.code), (409, "disk_tool_too_old"))
        self.assertEqual(TASKS, {})


class CommandTests(unittest.TestCase):
    def verify(self, report: dict, **arguments: object) -> tuple[int, str]:
        args = SimpleNamespace(
            base_url="http://example.test", output="json", log_level="info", id="chain-1", **arguments
        )
        response = SimpleNamespace(
            status_code=200,
            ok=True,
            text=json.dumps(report),
            content=b"{}",
            headers={},
            json=lambda: report,
            raise_for_status=lambda: None,
        )
        with patch("python.cli.api.client.requests.Session.request", return_value=response) as self.request:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as notes:
                return backup_commands.BackupCommands().verify(args), notes.getvalue()

    def test_the_command_asks_for_a_quick_check_and_says_what_it_leaves_open(self) -> None:
        left = [{"point_id": "p1", "disk_key": 1, "message": "the storage keeps no checksum"}]

        code, notes = self.verify(
            {"id": "chain-1", "result": "valid", "quick": True, "data_not_compared": left}, quick=True
        )

        self.assertEqual(code, 0)
        self.assertEqual(self.request.call_args.kwargs["json"], {"quick": True})
        self.assertIn("The data of 1 disk backup(s) was not compared: the storage keeps no checksum", notes)
        self.assertIn("whether the storage still holds it intact is not known", notes)

    def test_a_plain_verify_sends_and_prints_nothing_of_it(self) -> None:
        code, notes = self.verify({"id": "chain-1", "result": "valid"})

        self.assertEqual(code, 0)
        self.assertIsNone(self.request.call_args.kwargs["json"])
        self.assertNotIn("Quick check", notes)


if __name__ == "__main__":
    unittest.main()
