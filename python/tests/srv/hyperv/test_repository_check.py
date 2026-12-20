# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.plugins.hyperv import hyperv_backup, vhdx_tool
from python.srv.plugins.hyperv.hyperv import HyperVError, HyperVUnreachableError


STORAGE_ARGS = ["--mode", "s3", "--folder", "bucket", "--path", "et/vm/task-1", "--endpoint", "http://s3.example.test:9000"]
STORAGE_ENV = {"AWS_ACCESS_KEY_ID": "key", "AWS_SECRET_ACCESS_KEY": "secret"}

UNREACHABLE_LINES = [
    "S3 bucket 'bucket' is not accessible at endpoint http://s3.example.test:9000: "
    "Encountered network error when sending http request. Create the bucket or enable bucket auto-creation.",
    "Failed to initialize backup manager!",
    "Error: failed to initialize 's3' backup storage at 'bucket'",
    "{",
    '  "command": "info",',
    '  "status": "error",',
    '  "error": "failed to initialize \'s3\' backup storage at \'bucket\'"',
    "}",
]
UNREACHABLE_RESULT = {"command": "info", "status": "error", "error": "failed to initialize 's3' backup storage at 'bucket'"}


class FakeNode:
    def __init__(self, info_run: dict) -> None:
        self.info_run = info_run
        self.calls: list[tuple] = []

    def ensure_vm_host_connected(self, vm_id, hint=None):
        return {"name": "et-vm", "computer": "NODE-A", "state": "Off", "version": "12.0"}

    def get_service_type(self):
        return "Cluster"

    def ensure_disk_tool(self, node):
        return r"C:\Program Files\AltaStor\abr-vhdx-tool.exe"

    def take_host_notices(self, node):
        return list(getattr(self, "host_notices", []))

    def disk_volumes(self, vm_id):
        return []

    def run_disk_tool(self, node, args, *, env=None, on_progress=None, should_cancel=None, timeout=None):
        self.calls.append(("run_disk_tool", node, list(args), dict(env or {})))
        return self.info_run

    def create_recovery_checkpoint(self, vm_id, consistency="application"):
        self.calls.append(("create_recovery_checkpoint", vm_id, consistency))
        raise HyperVError("checkpoint refused by the test")


class RepositoryCheckBeforeCheckpointTests(unittest.TestCase):
    def _run(self, info_run: dict) -> tuple[FakeNode, Exception | None, unittest.mock.MagicMock]:
        node = FakeNode(info_run)
        task = {"id": "task-1", "hypervisor_id": "inv-1", "parameters": {}}
        repository = {"id": "repo-1", "name": "repo", "type": "s3"}
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            stack.enter_context(patch.object(hyperv_backup, "_get_hypervisor", return_value={"name": "HyperV-test"}))
            stack.enter_context(patch.object(hyperv_backup, "connection_settings", return_value={"host": "hv.example.test"}))
            stack.enter_context(
                patch.object(
                    hyperv_backup,
                    "_resolve_backup_target",
                    return_value=({"external_id": "vm-1", "name": "et-vm", "payload": {}}, []),
                )
            )
            stack.enter_context(patch.object(hyperv_backup, "_resolve_repository", return_value=repository))
            stack.enter_context(patch.object(hyperv_backup.vhdx_tool, "ensure_hyperv_repository"))
            stack.enter_context(
                patch.object(hyperv_backup.vhdx_tool, "storage_invocation", return_value=(STORAGE_ARGS, STORAGE_ENV))
            )
            stack.enter_context(
                patch.object(
                    hyperv_backup,
                    "_resolve_backup_storage_layout",
                    return_value=(root, root / "task-1", "et/vm/task-1"),
                )
            )
            stack.enter_context(patch.object(hyperv_backup, "ensure_private_directory"))
            stack.enter_context(patch.object(hyperv_backup, "_previous_manifest", return_value=(None, None)))
            stack.enter_context(patch.object(hyperv_backup, "_repository_label", return_value="repo (S3 bucket bucket)"))
            stack.enter_context(patch.object(hyperv_backup, "resolve_job_backup_mode", return_value=None))
            stack.enter_context(patch.object(hyperv_backup, "encryption_changed_since_last_backup", return_value=False))
            stack.enter_context(patch.object(hyperv_backup, "_remove_stranded_checkpoints"))
            stack.enter_context(patch.object(hyperv_backup, "cancel_requested", return_value=False))
            discard = stack.enter_context(patch.object(hyperv_backup, "_discard_task_backups", return_value=[]))
            stack.enter_context(patch.object(hyperv_backup, "open_node", return_value=contextlib.nullcontext(node)))
            error = None
            with self.assertLogs(hyperv_backup.logger, level="ERROR"):
                try:
                    hyperv_backup.run_hyperv_backup(task)
                except Exception as exc:
                    error = exc
        return node, error, discard

    def test_unreachable_repository_fails_before_any_checkpoint(self) -> None:
        node, error, discard = self._run({"exit_code": 1, "result": UNREACHABLE_RESULT, "lines": UNREACHABLE_LINES})

        self.assertIsInstance(error, hyperv_backup.HyperVBackupError)
        self.assertEqual(
            str(error),
            "NODE-A cannot reach repository repo (S3 bucket bucket): the S3 storage http://s3.example.test:9000 did not "
            "answer (a network error). Check the network between NODE-A and the S3 storage",
        )
        self.assertEqual(
            node.calls,
            [("run_disk_tool", "NODE-A", ["info", "--json", *STORAGE_ARGS], STORAGE_ENV)],
        )
        discard.assert_called_once()
        self.assertEqual(discard.call_args.args[2], [])
        self.assertEqual(discard.call_args.args[4], discard.call_args.args[3].parent)

    def test_reachable_repository_goes_on_to_the_checkpoint(self) -> None:
        node, error, _ = self._run(
            {"exit_code": 0, "result": {"command": "info", "status": "ok"}, "lines": ["{", "}"]}
        )

        self.assertIsInstance(error, hyperv_backup.HyperVBackupError)
        self.assertIn("could not checkpoint", str(error))
        self.assertEqual([call[0] for call in node.calls], ["run_disk_tool", "create_recovery_checkpoint"])


SMB_ARGS = ["--mode", "file", "--folder", "\\\\nas.example.test\\backups\\vm\\task-1"]
SMB_ENV = {"ABR_SMB_SHARE": "\\\\nas.example.test\\backups", "ABR_SMB_USER": "NAS\\reader", "ABR_SMB_PASSWORD": "secret"}
OK_RUN = {"exit_code": 0, "result": {"status": "ok"}, "lines": ["{", "}"]}
WRITE_REFUSED = {
    "exit_code": 1,
    "result": {"status": "error", "error": "failed to save metadata for 'abr-write-check'"},
    "lines": ["Failed to create file '\\\\nas.example.test\\backups\\vm\\task-1/abr-write-check.abrm'!"],
}


class _ScriptedNode:
    def __init__(self, runs: dict[str, dict]) -> None:
        self.runs = runs
        self.calls: list[list[str]] = []

    def ensure_host_bundle(self, node):
        return "C:\\ProgramData\\AltaStor\\abr-hyperv\\0123"

    def run_disk_tool(self, node, args, *, env=None, should_cancel=None, timeout=None, **kwargs):
        self.calls.append(list(args))
        return self.runs.get(args[0], OK_RUN)


SMB_REPOSITORY = {"id": "repo-1", "name": "Shared", "type": "smb", "path": "/mnt/hv"}


class RepositoryWriteCheckTests(unittest.TestCase):
    def _check(self, runs: dict[str, dict], repository: dict | None = None, free: int | None = 50 * 1024**3):
        node = _ScriptedNode(runs)
        notes: list[str] = []
        with patch.object(hyperv_backup, "cancel_requested", return_value=False), patch.object(
            hyperv_backup, "filesystem_free_bytes", return_value=free
        ), patch.object(hyperv_backup, "_emit", side_effect=lambda cb, stage, progress, message, **kw: notes.append(message)):
            try:
                hyperv_backup._check_repository_access(
                    node, "NODE-A", SMB_ARGS, SMB_ENV, "Shared", "task-1", None, repository or SMB_REPOSITORY
                )
                error = None
            except hyperv_backup.HyperVBackupError as exc:
                error = exc
        return node, error, notes

    def test_a_share_the_account_can_write_passes_and_the_check_file_is_removed(self) -> None:
        node, error, notes = self._check({})

        self.assertIsNone(error)
        self.assertEqual(
            node.calls,
            [
                ["info", "--json", *SMB_ARGS],
                [
                    "meta_save", "--json", "--name", "abr-write-check", *SMB_ARGS,
                    "--source", "C:\\ProgramData\\AltaStor\\abr-hyperv\\0123\\scripts\\tool_info.ps1",
                ],
                ["remove", "--json", "--force", "--name", "abr-write-check", *SMB_ARGS],
            ],
        )
        self.assertEqual(notes, ["Repository Shared is reachable and writable from NODE-A"])

    def test_an_account_that_may_only_read_fails_before_the_checkpoint_naming_the_account_and_share(self) -> None:
        node, error, _ = self._check({"meta_save": WRITE_REFUSED})

        self.assertIsNotNone(error)
        self.assertTrue(
            str(error).startswith(
                "NODE-A can read repository Shared but cannot write to it: the account NAS\\reader has no write "
                "access to \\\\nas.example.test\\backups. Give it write access to the share, or set an account that has it ("
            ),
            str(error),
        )
        self.assertEqual([call[0] for call in node.calls], ["info", "meta_save"])

    def test_in_lock_mode_a_refused_write_check_names_the_cause_found_as_the_host(self) -> None:
        node = _ScriptedNode({"meta_save": WRITE_REFUSED})
        cause = "the session folder /mnt/hv/vm/task-1 is not open for the host account NAS\\abr-hosts"
        with patch.object(hyperv_backup, "cancel_requested", return_value=False), patch.object(
            hyperv_backup, "filesystem_free_bytes", return_value=50 * 1024**3
        ), patch.object(hyperv_backup.session_lock, "host_access_problem", return_value=cause) as diagnosed:
            with self.assertRaises(hyperv_backup.HyperVBackupError) as raised:
                hyperv_backup._check_repository_access(
                    node, "NODE-A", SMB_ARGS, SMB_ENV, "Shared", "task-1", None, SMB_REPOSITORY,
                    session=Path("/mnt/hv/vm/task-1"),
                )

        self.assertTrue(str(raised.exception).endswith(f". The cause: {cause}"))
        self.assertEqual(diagnosed.call_args.args, (SMB_REPOSITORY, Path("/mnt/hv/vm/task-1")))

    def test_a_full_share_is_named_as_out_of_space_not_as_a_permission(self) -> None:
        _node, error, _ = self._check({"meta_save": WRITE_REFUSED}, free=1024)

        self.assertIn("NODE-A cannot write to repository Shared: The repository 'Shared' at /mnt/hv ran out of space", str(error))
        self.assertNotIn("write access", str(error))

    def test_a_check_file_that_cannot_be_removed_does_not_fail_the_backup(self) -> None:
        with self.assertLogs(hyperv_backup.logger, "WARNING"):
            _node, error, notes = self._check({"remove": {"exit_code": 1, "result": None, "lines": ["Error: busy"]}})

        self.assertIsNone(error)
        self.assertEqual(notes, ["Repository Shared is reachable and writable from NODE-A"])

    def test_an_s3_repository_is_only_read(self) -> None:
        node, error, _ = self._check({}, repository={"id": "repo-2", "name": "S3", "type": "s3"})

        self.assertIsNone(error)
        self.assertEqual([call[0] for call in node.calls], ["info"])


class LostHostMessageTests(unittest.TestCase):
    _run = RepositoryCheckBeforeCheckpointTests._run

    def _lost(self, where: str) -> Exception | None:
        lost = HyperVUnreachableError("hv.example.test", [5985], "the connection dropped", protocol="http")

        def drop(*args, **kwargs):
            raise lost

        target = {"tool": "ensure_disk_tool", "connect": "ensure_vm_host_connected", "checkpoint": "create_recovery_checkpoint"}[where]
        with patch.object(FakeNode, target, side_effect=drop):
            _node, error, _discard = self._run({"exit_code": 0, "result": {"command": "info", "status": "ok"}, "lines": ["{", "}"]})
        return error

    def test_a_connection_lost_between_steps_names_the_host_and_the_vm(self) -> None:
        for where in ("tool", "connect"):
            with self.subTest(where=where):
                error = self._lost(where)

                self.assertIsInstance(error, hyperv_backup.HyperVBackupError)
                self.assertEqual(
                    str(error),
                    "Cannot reach Hyper-V host hv.example.test over WinRM (HTTP, port 5985) while backing up et-vm: "
                    "the connection dropped",
                )

    def test_a_step_that_names_itself_keeps_its_own_words(self) -> None:
        error = self._lost("checkpoint")

        self.assertIn("could not checkpoint et-vm", str(error))
        self.assertIn("did not answer WinRM over HTTP on port 5985", str(error))

    def test_other_failures_keep_their_message(self) -> None:
        _node, error, _discard = self._run({"exit_code": 0, "result": {"command": "info", "status": "ok"}, "lines": ["{", "}"]})

        self.assertIn("checkpoint refused by the test", str(error))
        self.assertNotIn("Cannot reach", str(error))

    def test_a_host_that_never_answered_still_gets_a_sentence(self) -> None:
        lost = HyperVUnreachableError("hv.example.test", [5985, 5986])

        self.assertEqual(
            hyperv_backup.lost_host_message(lost, "et-vm"),
            "Cannot reach Hyper-V host hv.example.test over WinRM while backing up et-vm: it did not answer",
        )


class FailureMessageTests(unittest.TestCase):
    def test_tool_diagnostics_lead_the_error(self) -> None:
        message = vhdx_tool.failure_message(UNREACHABLE_RESULT, UNREACHABLE_LINES, 1)

        self.assertEqual(
            message,
            "S3 bucket 'bucket' is not accessible at endpoint http://s3.example.test:9000: Encountered network "
            "error when sending http request. Create the bucket or enable bucket auto-creation.; "
            "Failed to initialize backup manager!; failed to initialize 's3' backup storage at 'bucket'",
        )

    def test_only_the_last_diagnostic_lines_are_kept(self) -> None:
        lines = [f"note {number}" for number in range(10)] + ["Error: broken"]

        message = vhdx_tool.failure_message(None, lines, 1)

        self.assertEqual(message, "note 5; note 6; note 7; note 8; note 9; broken")

    def test_no_output_falls_back_to_the_exit_code(self) -> None:
        self.assertEqual(vhdx_tool.failure_message(None, [], 3), "exit code 3")

    def test_lost_change_tracking_is_read_from_the_tool_error_only(self) -> None:
        lost = {"status": "error", "error": "resilient change tracking does not know this id; start a new chain"}
        unrelated = {"status": "error", "error": "failed to initialize 's3' backup storage at 'bucket'"}
        noisy_lines = ["resilient change tracking id rctX:1 opened", "Error: failed to initialize 's3' backup storage"]

        self.assertTrue(vhdx_tool.change_tracking_lost(lost, [], 1))
        self.assertFalse(vhdx_tool.change_tracking_lost(unrelated, noisy_lines, 1))


if __name__ == "__main__":
    unittest.main()
