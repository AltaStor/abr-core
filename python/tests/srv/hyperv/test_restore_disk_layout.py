# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import functools
import unittest
from unittest.mock import patch

from python.srv.plugins.hyperv import hyperv_restore, vhdx_tool
from python.srv.plugins.hyperv.disk_lanes import DisksProgress
from python.srv.plugins.hyperv.hyperv import _ToolOutput

MIB = 2**20
TARGET = r"D:\Hyper-V\vm\disk.vhdx"


def _meter(progress_callback) -> DisksProgress:
    """The progress of a restore of one disk, kept as the restore keeps it."""
    return DisksProgress(functools.partial(hyperv_restore._emit, progress_callback), base=12, span=70, count=1)


def _tool(*, block_size: bool, fixed: bool):
    """A server whose abr-vhdx-tool knows the given layout options."""
    knows = {vhdx_tool._BLOCK_SIZE_TEXT: block_size, vhdx_tool._FIXED_DISK_TEXT: fixed}
    return patch.object(vhdx_tool, "_local_tool_mentions", side_effect=lambda text: knows.get(text, False))


class BlockSizeTests(unittest.TestCase):
    def test_a_block_size_a_vhdx_can_have_is_kept(self) -> None:
        for size in (1 * MIB, 2 * MIB, 32 * MIB, 256 * MIB):
            self.assertEqual(vhdx_tool.vhdx_block_size(size), size)
        self.assertEqual(vhdx_tool.vhdx_block_size("1048576"), MIB)

    def test_any_other_value_leaves_the_default(self) -> None:
        # 512 KiB is the block size of a VHD, which a VHDX cannot have.
        for value in (0, None, "", "unknown", 512 * 1024, 3_000_000, 512 * MIB, -MIB):
            self.assertEqual(vhdx_tool.vhdx_block_size(value), 0)


class CreatedDiskLayoutTests(unittest.TestCase):
    def test_a_dynamic_disk_gets_the_block_size_of_its_source(self) -> None:
        with _tool(block_size=True, fixed=True):
            self.assertEqual(vhdx_tool.created_disk_layout("dynamic", MIB), (["--block-size", "1048576"], False))

    def test_a_source_without_a_usable_block_size_gets_the_default(self) -> None:
        with _tool(block_size=True, fixed=True):
            self.assertEqual(vhdx_tool.created_disk_layout("dynamic", 0), ([], False))
            self.assertEqual(vhdx_tool.created_disk_layout("dynamic", 512 * 1024), ([], False))

    def test_a_fixed_disk_is_created_as_fixed_and_not_converted(self) -> None:
        with _tool(block_size=True, fixed=True):
            self.assertEqual(vhdx_tool.created_disk_layout("fixed", MIB), (["--fixed"], False))

    def test_an_older_tool_gets_neither_option_and_a_fixed_disk_is_converted(self) -> None:
        with _tool(block_size=False, fixed=False):
            self.assertEqual(vhdx_tool.created_disk_layout("dynamic", MIB), ([], False))
            self.assertEqual(vhdx_tool.created_disk_layout("fixed", MIB), ([], True))


class AllocationProgressTests(unittest.TestCase):
    def test_the_line_of_a_fixed_disk_being_filled_gives_its_percent(self) -> None:
        self.assertEqual(vhdx_tool.allocation_percent(rf"Allocating '{TARGET}': 39% done"), 39)
        self.assertEqual(vhdx_tool.allocation_percent(r"Allocating 'D:\it's here\disk.vhdx': 100% done"), 100)

    def test_other_lines_give_none(self) -> None:
        for line in ("39%", rf"Created fixed VHDX '{TARGET}' of 8589934592 bytes", "Allocating: 39% done", ""):
            self.assertIsNone(vhdx_tool.allocation_percent(line))

    def test_the_tool_output_passes_it_on_and_keeps_the_line(self) -> None:
        progress, allocated = [], []
        output = _ToolOutput(progress.append, on_allocation=allocated.append)

        output.feed(rf"Allocating '{TARGET}': 39% done")
        output.feed("12%")
        output.feed("ABR_TOOL_EXIT=0")

        self.assertEqual((progress, allocated), ([12], [39]))
        self.assertEqual(output.lines, [rf"Allocating '{TARGET}': 39% done"])
        self.assertEqual(output.exit_code, 0)

    def test_a_session_is_told_a_quarter_at_a_time(self) -> None:
        notes: list[dict] = []
        report = hyperv_restore._allocation_reporter(notes.append, _meter(notes.append), "SCSI0:1")

        for percent in (4, 20, 26, 39, 55, 78, 99):
            report(percent)

        messages = [note["message"] for note in notes]
        self.assertEqual(
            messages,
            [f"Windows is filling the new fixed disk SCSI0:1 with zeros: {percent}% done" for percent in (26, 55, 99)],
        )


class _Node:
    def __init__(self, runs: int) -> None:
        self.runs = runs
        self.commands: list[list[str]] = []
        self.kwargs: list[dict] = []

    def run_disk_tool(self, node_name, command, **kwargs):
        self.commands.append(command)
        self.kwargs.append(kwargs)
        return {"exit_code": 0, "result": {"status": "ok"}, "lines": []}


class RestoreCommandTests(unittest.TestCase):
    def _restore(self, layers: int, layout: list[str]) -> _Node:
        node = _Node(layers)
        runs = [{"abr_path": f"/repo/s{n}", "abr_backup_name": f"01-disk-{n}.vhdx"} for n in range(layers)]
        with (
            patch.object(hyperv_restore, "env_int", return_value=3),
            patch.object(hyperv_restore.vhdx_tool, "storage_invocation", return_value=(["--path", "/repo"], {})),
        ):
            hyperv_restore._restore_disk_layers(
                node,
                "HV-01",
                runs,
                TARGET,
                repository={"type": "s3", "name": "Repo"},
                encryption_key="",
                task_id="task-1",
                slot="SCSI0:0",
                vm_name="vm",
                label="Restoring disk 1/1",
                meter=_meter(lambda note: None),
                index=1,
                progress_timeout=600,
                progress_callback=lambda note: None,
                layout=layout,
            )
        return node

    def test_the_run_that_creates_the_disk_gets_the_layout(self) -> None:
        node = self._restore(1, ["--block-size", "1048576"])

        command = node.commands[0]
        self.assertEqual(command[command.index("--block-size") + 1], "1048576")
        self.assertEqual(command[command.index("--vhdx") + 1], TARGET)

    def test_an_incremental_applied_onto_the_disk_gets_none(self) -> None:
        node = self._restore(2, ["--fixed"])

        self.assertEqual(["--fixed" in command for command in node.commands], [True, False])
        self.assertEqual(["--force" in command for command in node.commands], [False, True])

    def test_the_creation_of_a_fixed_disk_is_followed(self) -> None:
        node = self._restore(1, ["--fixed"])

        self.assertTrue(callable(node.kwargs[0]["on_allocation"]))

    def test_the_session_is_told_of_the_layout(self) -> None:
        self.assertEqual(
            hyperv_restore._layout_note({"layout": ["--block-size", "1048576"]}),
            ", into a VHDX with the source's block size of 1 MiB",
        )
        self.assertEqual(
            hyperv_restore._layout_note({"layout": ["--fixed"]}),
            ", into a fixed VHDX that Windows fills with zeros first",
        )
        self.assertEqual(hyperv_restore._layout_note({"layout": []}), "")


if __name__ == "__main__":
    unittest.main()
