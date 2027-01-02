# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import functools
import unittest
from unittest.mock import patch

from python.srv.plugins.hyperv import hyperv_backup, hyperv_restore
from python.srv.plugins.hyperv.disk_lanes import DisksProgress
from python.srv.plugins.hyperv.hyperv_restore import HyperVRestoreError

SHARE = r"\\server\share"
READ_LOST = "Error reading file, expected 1052430 bytes, got 0 bytes!; Failed to read from data file!; failed to load data range 804"
NEW_READ_LOST = r"reading 1052430 bytes at 4096 of '\\server\share\job\01-disk-0.vhdx.abrd' failed, after 0 bytes: No such file or directory"
CUT_SHORT = r"reading 1052430 bytes at 4096 of '\\server\share\job\01-disk-1.vhdx.abrd' failed, after 812 bytes: the file ends there"
WRONG_KEY = "Failed to decrypt backup chunk 180: the key given is not the key of the backup"
HOST_GONE = "Error: failed to write 4194304 bytes at offset 759169024: The device is not ready."

UNOPENED = (
    rf"Directory does not exist '{SHARE}\job'!; Failed to initialize backup manager!; "
    rf"failed to initialize 'file' backup storage at '{SHARE}\job'"
)

DAMAGED = (
    "Created dynamic VHDX 'D:\\vm\\disk.vhdx' of 2147483648 bytes",
    "CRC32C mismatch for restored chunk 180!",
    "Error: failed to read 4194304 bytes at offset 754974720 of the chain",
    "Removed the unfinished virtual disk 'D:\\vm\\disk.vhdx'",
    "Error: failed to load data range 180 of backup '01-disk-0.vhdx'",
)


def _meter(progress_callback) -> DisksProgress:
    """The progress of a restore of one disk, kept as the restore keeps it."""
    return DisksProgress(functools.partial(hyperv_restore._emit, progress_callback), base=12, span=70, count=1)


def ok() -> dict:
    return {"exit_code": 0, "result": {"status": "ok"}, "lines": []}


def failed(error: str, lines: tuple[str, ...] = ()) -> dict:
    return {"exit_code": 1, "result": {"status": "error", "error": error}, "lines": list(lines)}


class _Node:
    def __init__(self, *results: dict) -> None:
        self.results = list(results)
        self.commands: list[list[str]] = []
        self.removed: list[list[str]] = []

    def run_disk_tool(self, node_name, command, **_kwargs):
        self.commands.append(command)
        return self.results.pop(0)

    def remove_files(self, node_name, paths):
        self.removed.append(list(paths))
        return []


class RestoreShareLossTests(unittest.TestCase):
    def setUp(self) -> None:
        self.notes: list[dict] = []
        for target, value in (
            ("_storage_opens", ""),
            ("env_int", 3),
            ("reconnect_seconds", 300),
        ):
            patcher = patch.object(hyperv_restore, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        invocation = patch.object(
            hyperv_restore.vhdx_tool, "storage_invocation", return_value=(["--path", r"\\server\share\job"], {"ABR_SMB_SHARE": SHARE})
        )
        invocation.start()
        self.addCleanup(invocation.stop)

    def _restore(self, node: _Node, layers: int = 1, repository: dict | None = None) -> None:
        runs = [{"abr_path": f"/repo/s{n}", "abr_backup_name": f"01-disk-{n}.vhdx", "point_id": f"point-{n}"} for n in range(layers)]
        hyperv_restore._restore_disk_layers(
            node,
            "HV-01",
            runs,
            r"D:\Hyper-V\vm\disk.vhdx",
            repository=repository or {"type": "local", "name": "Repo"},
            encryption_key="",
            task_id="task-1",
            slot="SCSI0:0",
            vm_name="vm",
            label="Restoring disk 1/1",
            meter=_meter(self.notes.append),
            index=1,
            progress_timeout=600,
            progress_callback=self.notes.append,
        )

    def _messages(self) -> list[str]:
        return [str(note.get("message")) for note in self.notes]

    def test_a_disk_whose_share_dropped_is_restored_again_from_the_start(self) -> None:
        node = _Node(failed(READ_LOST), ok())

        self._restore(node)

        self.assertEqual(len(node.commands), 2)
        self.assertEqual(node.removed, [[r"D:\Hyper-V\vm\disk.vhdx"]])
        self.assertTrue(any(f"HV-01 lost the repository share {SHARE} while reading disk SCSI0:0" in m and "(attempt 2 of 3)" in m for m in self._messages()))

    def test_the_read_failure_of_vhdx_tools_26_12_counts_as_a_lost_share(self) -> None:
        node = _Node(failed(NEW_READ_LOST), ok())

        self._restore(node)

        self.assertEqual(len(node.commands), 2)
        self.assertTrue(any("(attempt 2 of 3)" in m for m in self._messages()))

    def test_a_chain_starts_again_from_its_full_backup(self) -> None:
        node = _Node(ok(), failed(READ_LOST), ok(), ok())

        self._restore(node, layers=2)

        names = [command[command.index("--name") + 1] for command in node.commands]
        self.assertEqual(names, ["01-disk-0.vhdx", "01-disk-1.vhdx", "01-disk-0.vhdx", "01-disk-1.vhdx"])
        self.assertEqual(["--force" in command for command in node.commands], [False, True, False, True])

    def test_a_chain_read_in_one_run_is_restored_again_too(self) -> None:
        node = _Node(failed(READ_LOST), ok())
        runs = [{"abr_path": "/repo", "abr_backup_name": "01-disk-0.vhdx and 1 incremental(s) on it", "source_names": ["s0\\01-disk-0.vhdx", "s1\\01-disk-1.vhdx"]}]

        hyperv_restore._restore_disk_layers(
            node,
            "HV-01",
            runs,
            r"D:\Hyper-V\vm\disk.vhdx",
            repository={"type": "local", "name": "Repo"},
            encryption_key="",
            task_id="task-1",
            slot="SCSI0:0",
            vm_name="vm",
            label="Restoring disk 1/1",
            meter=_meter(self.notes.append),
            index=1,
            progress_timeout=600,
            progress_callback=self.notes.append,
        )

        self.assertEqual([command[command.index("--source-names") + 1] for command in node.commands], ["s0\\01-disk-0.vhdx,s1\\01-disk-1.vhdx"] * 2)
        self.assertEqual(node.removed, [[r"D:\Hyper-V\vm\disk.vhdx"]])
        self.assertTrue(any("while reading disk SCSI0:0 from 01-disk-0.vhdx and 1 incremental(s) on it" in m and "(attempt 2 of 3)" in m for m in self._messages()))

    def test_a_failure_that_is_not_the_share_ends_the_restore_at_once(self) -> None:
        node = _Node(failed("The encryption key does not match"))

        with self.assertRaises(HyperVRestoreError) as caught:
            self._restore(node)

        self.assertEqual(len(node.commands), 1)
        self.assertIn("The encryption key does not match", str(caught.exception))
        self.assertEqual(node.removed, [])

    def test_damaged_data_ends_the_restore_at_once_and_names_the_chain_to_verify(self) -> None:
        texts = {
            "CRC32C mismatch for restored chunk 180": DAMAGED,
            "ZSTD decompression error: Data corruption detected": ("ZSTD decompression error: Data corruption detected", DAMAGED[-1]),
            CUT_SHORT: (f"Error: {CUT_SHORT}", "Failed to read from data file!", DAMAGED[-1]),
            f"CRC32C mismatch for restored chunk 180; {HOST_GONE.removeprefix('Error: ').rstrip('.')}": (DAMAGED[1], HOST_GONE, DAMAGED[-1]),
            "Stored size mismatch for restored chunk 180": ("Stored size mismatch for restored chunk 180!", DAMAGED[-1]),
        }
        for repository in ({"type": "local", "name": "Repo"}, {"type": "s3", "name": "Bucket", "bucket": "backups"}):
            for told, lines in texts.items():
                with self.subTest(told=told, repository=repository["type"]):
                    node = _Node(ok(), failed("failed to load data range 180 of backup '01-disk-1.vhdx'", lines))

                    with patch.dict(hyperv_restore.BACKUPS, {"point-1": {"chain_id": "chain-7"}}), self.assertRaises(HyperVRestoreError) as caught:
                        self._restore(node, layers=2, repository=repository)

                    self.assertEqual(len(node.commands), 2)
                    self.assertEqual(
                        str(caught.exception),
                        f"Restoring disk SCSI0:0 from 01-disk-1.vhdx failed: the backup data is damaged: {told}. Run abr backup verify "
                        "--id chain-7 to mark the damaged restore points, and restore from an earlier restore point that is intact",
                    )

    def test_a_key_that_is_not_the_one_of_the_backup_ends_the_restore_at_once_and_is_not_called_damage(self) -> None:
        for told in (WRONG_KEY, "Failed to decrypt backup chunk 180!"):
            for repository in ({"type": "local", "name": "Repo"}, {"type": "s3", "name": "Bucket", "bucket": "backups"}):
                with self.subTest(told=told, repository=repository["type"]):
                    node = _Node(failed("failed to load data range 180 of backup '01-disk-0.vhdx'", (told, DAMAGED[-1])))

                    with self.assertRaises(HyperVRestoreError) as caught:
                        self._restore(node, repository=repository)

                    self.assertEqual(
                        str(caught.exception),
                        f"Restoring disk SCSI0:0 from 01-disk-0.vhdx failed: the backup data could not be decrypted: {told.rstrip('!')}. "
                        "Give the encryption key this restore point was made with",
                    )

    def test_a_share_lost_besides_damaged_data_is_waited_for(self) -> None:
        for found in (DAMAGED[1], CUT_SHORT, WRONG_KEY):
            for lost in (READ_LOST.split("; ")[0], NEW_READ_LOST, "The specified network name is no longer available."):
                with self.subTest(found=found, lost=lost):
                    node = _Node(failed("failed to load data range 180 of backup '01-disk-0.vhdx'", (found, lost)), ok())

                    self._restore(node)

                    self.assertEqual(len(node.commands), 2)

    def test_a_share_that_does_not_come_back_in_time_ends_the_restore_naming_the_wait(self) -> None:
        node = _Node(failed(READ_LOST))

        with patch.object(hyperv_restore, "_wait_for_storage", return_value=" (the host says why)"), self.assertRaises(HyperVRestoreError) as caught:
            self._restore(node)

        self.assertIn(f"lost the repository share {SHARE}", str(caught.exception))
        self.assertIn("could not open it again within 300 s (the host says why). Check the network between", str(caught.exception))

    def test_a_disk_that_fails_on_every_attempt_says_the_share_came_back_each_time(self) -> None:
        node = _Node(failed(READ_LOST), failed(READ_LOST), failed(READ_LOST))

        with self.assertRaises(HyperVRestoreError) as caught:
            self._restore(node)

        self.assertEqual(len(node.commands), 3)
        self.assertIn("could not be read on any of 3 attempts", str(caught.exception))
        self.assertIn("Error reading file", str(caught.exception))

    def test_a_share_lost_before_the_tool_opened_it_is_waited_for(self) -> None:
        for error in (UNOPENED, f"HV-01 cannot open the repository share {SHARE} as u: some text in the language of the host (error 1311)"):
            with self.subTest(error=error), patch.object(hyperv_backup, "_storage_opens", return_value=""):
                node = _Node(failed(error), ok())
                self._restore(node)
                self.assertEqual(len(node.commands), 2)
        for reason in ("", f"HV-01 cannot open the repository share {SHARE} as u: The network path was not found"):
            with self.subTest(reason=reason):
                node = _Node(failed(UNOPENED), ok())

                with patch.object(hyperv_backup, "_storage_opens", return_value=reason):
                    self._restore(node)

                self.assertEqual(len(node.commands), 2)
                self.assertTrue(any("lost the repository share" in m and "(attempt 2 of 3)" in m for m in self._messages()))

    def test_a_folder_the_host_cannot_open_on_a_share_it_opens_ends_the_restore_at_once(self) -> None:
        node = _Node(failed(UNOPENED))

        with patch.object(hyperv_backup, "_storage_opens", return_value=UNOPENED), self.assertRaises(HyperVRestoreError) as caught:
            self._restore(node)

        self.assertEqual(str(caught.exception), f"Restoring disk SCSI0:0 from 01-disk-0.vhdx failed: {UNOPENED}")
        self.assertEqual((node.removed, self.notes), ([], []))

    def test_an_s3_storage_the_tool_cannot_open_is_not_probed_as_a_share(self) -> None:
        node = _Node(failed(UNOPENED.replace("'file'", "'s3'")))

        with patch.object(hyperv_backup, "_storage_opens") as probe, self.assertRaises(HyperVRestoreError):
            self._restore(node, repository={"type": "s3", "name": "Bucket", "bucket": "backups"})

        probe.assert_not_called()

    def test_a_lost_network_name_is_waited_out_too(self) -> None:
        node = _Node(failed("The specified network name is no longer available."), ok())

        self._restore(node)

        self.assertEqual(len(node.commands), 2)


if __name__ == "__main__":
    unittest.main()
