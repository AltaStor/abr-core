# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import threading
import unittest
from unittest.mock import patch

from python.srv.core.subprocess_util import ProcessCancelled
from python.srv.plugins.hyperv import disk_lanes, hyperv_backup
from python.srv.plugins.hyperv.disk_lanes import DisksProgress, run_in_lanes
from python.srv.plugins.hyperv.hyperv import HyperVNode

WAIT = 5


class _Lanes:
    """A node whose lanes are named connections, so a test can see which disk ran where."""

    def __init__(self) -> None:
        self.name = "node"
        self.opened: list[_Lanes] = []
        self.released: list[str] = []

    def lane(self) -> _Lanes:
        other = _Lanes()
        other.name = f"lane {len(self.opened) + 1}"
        other.released = self.released
        self.opened.append(other)
        return other

    def release(self) -> None:
        self.released.append(self.name)


class RunInLanesTests(unittest.TestCase):
    def test_one_lane_runs_the_disks_one_after_another_on_the_node_itself(self) -> None:
        node = _Lanes()

        results = run_in_lanes(
            node, ["a", "b", "c"], lambda connection, item, _halted: (connection.name, item), lanes=1
        )

        self.assertEqual(results, [("node", "a"), ("node", "b"), ("node", "c")])
        self.assertEqual(node.opened, [])

    def test_two_lanes_run_two_disks_at_once_each_on_a_connection_of_its_own(self) -> None:
        node = _Lanes()
        both_running = threading.Barrier(2, timeout=WAIT)

        def work(connection, item, _halted):
            both_running.wait()
            return connection.name, item

        results = run_in_lanes(node, ["a", "b"], work, lanes=2)

        self.assertEqual(sorted(name for name, _item in results), ["lane 1", "node"])
        self.assertEqual([item for _name, item in results], ["a", "b"])
        self.assertEqual(node.released, ["lane 1"])

    def test_the_results_keep_the_order_of_the_disks_whatever_finishes_first(self) -> None:
        second_done = threading.Event()

        def work(_connection, item, _halted):
            if item == "first":
                second_done.wait(WAIT)
            else:
                second_done.set()
            return item

        self.assertEqual(run_in_lanes(_Lanes(), ["first", "second"], work, lanes=2), ["first", "second"])

    def test_a_failed_disk_stops_the_running_ones_starts_no_other_and_is_raised(self) -> None:
        started: list[str] = []
        running = threading.Event()

        def work(_connection, item, halted):
            started.append(item)
            if item == "a":
                running.wait(WAIT)
                raise RuntimeError("disk a failed")
            running.set()
            for _ in range(500):
                if halted():
                    raise ProcessCancelled("cancellation requested")
                threading.Event().wait(0.01)
            return item

        with self.assertRaisesRegex(RuntimeError, "disk a failed"):
            run_in_lanes(_Lanes(), ["a", "b", "c"], work, lanes=2)
        self.assertEqual(sorted(started), ["a", "b"])

    def test_a_lane_that_cannot_connect_fails_the_run(self) -> None:
        node = _Lanes()
        node.lane = lambda: (_ for _ in ()).throw(ConnectionError("no answer on 5985"))
        gate = threading.Event()

        def work(_connection, item, halted):
            gate.wait(0.2)
            return item

        with self.assertRaisesRegex(ConnectionError, "no answer"):
            run_in_lanes(node, ["a", "b"], work, lanes=2)


class DisksProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.notes: list[tuple] = []
        self.meter = DisksProgress(
            lambda *args, **counters: self.notes.append((args, counters)), base=20, span=60, count=2
        )

    def test_the_session_progress_is_the_mean_of_the_disks(self) -> None:
        self.meter.reporter(1, "Backing up disk 1/2")(50, 0)
        self.meter.reporter(2, "Backing up disk 2/2")(100, 0)

        self.assertEqual([args[1] for args, _ in self.notes], [35, 65])
        self.assertEqual(self.notes[-1][0][2], "Backing up disk 2/2: 100%")

    def test_the_bytes_read_are_those_of_the_finished_disks_and_the_share_of_the_running_ones(self) -> None:
        self.meter.done(1, read_bytes=300, sent_bytes=100)
        self.meter.reporter(2, "Backing up disk 2/2", disk_bytes=1000)(40, 0)

        self.assertEqual(self.notes[-1][1]["processed_bytes"], 700)
        self.assertEqual((self.meter.read_bytes, self.meter.sent_bytes), (700, 100))

    def test_an_incremental_tells_no_bytes(self) -> None:
        self.meter.reporter(1, "Backing up disk 1/2")(40, 0)

        self.assertNotIn("processed_bytes", self.notes[-1][1])

    def test_a_layer_of_a_restore_covers_its_share_of_the_disk(self) -> None:
        second_of_two = self.meter.reporter(1, "Restoring disk 1/2, backup 2/2", start=0.5, share=0.5)

        second_of_two(50, 0)

        self.assertEqual(self.meter.position, 20 + int(60 * 0.75 / 2))


class _Client:
    def __init__(self, name: str) -> None:
        self.name = name
        self.closed = False

    def close(self) -> None:
        self.closed = True


class NodeLaneTests(unittest.TestCase):
    def test_a_lane_shares_what_the_node_learned_and_has_clients_of_its_own(self) -> None:
        opened = iter([_Client("main"), _Client("lane")])
        with patch.object(HyperVNode, "_open", side_effect=lambda _host: next(opened)):
            node = HyperVNode("hv.example", "user", "secret", protocol="http")
            node.connect()
            node._tool_paths["NODE-A"] = r"C:\ProgramData\AltaStor\abr-hyperv\tool.exe"
            lane = node.lane()

        self.assertEqual((node._client.name, lane._client.name), ("main", "lane"))
        self.assertIs(lane._tool_paths, node._tool_paths)
        lane.release()
        self.assertEqual((node._client.closed, lane._client), (False, None))
        self.assertEqual(node._tool_paths, {"NODE-A": r"C:\ProgramData\AltaStor\abr-hyperv\tool.exe"})


WRITTEN = {"exit_code": 0, "result": {"status": "ok", "raw_data_size": 100, "stored_data_size": 50, "rct_id": "rct-2"}}


class _ToolNode:
    """Runs abr-vhdx-tool nowhere and keeps which connection backed up which disk."""

    def __init__(self, name: str = "node", runs: list | None = None, both_running=None) -> None:
        self.name = name
        self.runs = runs if runs is not None else []
        self.both_running = both_running

    def lane(self) -> _ToolNode:
        return _ToolNode("lane", self.runs, self.both_running)

    def release(self) -> None:
        pass

    def run_disk_tool(self, node, args, **kwargs):
        if self.both_running is not None:
            self.both_running.wait()
        self.runs.append((self.name, args[args.index("--vhdx") + 1]))
        return WRITTEN


def _disk(slot: str, path: str) -> dict:
    return {
        "slot": slot,
        "checkpoint_path": path,
        "datastore_path": path,
        "chain_paths": [path],
        "uuid": f"uuid-{slot}",
        "capacity_bytes": 1 << 30,
        "capacity_gb": 1,
        "allocated_bytes": 1 << 28,
        "controller_type": "SCSI",
        "controller_number": 0,
        "controller_location": int(slot[-1]),
        "logical_sector_size": 512,
        "physical_sector_size": 4096,
        "block_size": 1 << 25,
        "vhd_format": "VHDX",
        "vhd_type": "Dynamic",
        "source_disk_type_code": 3,
        "source_disk_type_name": "Dynamic",
        "source_disk_eager_zeroed": False,
    }


class BackUpDisksInLanesTests(unittest.TestCase):
    def _back_up(self, node: _ToolNode, parallel: int) -> tuple[list[dict], list[dict]]:
        notes: list[dict] = []
        root = self.enterContext(tempfile.TemporaryDirectory())
        with (
            patch.dict("os.environ", {"ALTASTOR_HYPERV_PARALLEL_DISKS": str(parallel)}),
            patch.object(hyperv_backup, "cancel_requested", return_value=False),
        ):
            outputs = hyperv_backup._back_up_disks(
                node,
                "NODE-A",
                [_disk("SCSI 0:0", r"C:\VMs\vm\disk0.avhdx"), _disk("SCSI 0:1", r"C:\VMs\vm\disk1.avhdx")],
                task_id="task-1",
                vm_name="vm",
                incremental=False,
                change_ids={},
                storage_args=["--mode", "file", "--folder", root],
                storage_env={},
                repository={"id": "repo-1", "name": "Local", "type": "local", "path": root},
                abr_path=root,
                repository_label="Local",
                compression_level=3,
                encryption_key="",
                tool_timeout_seconds=900,
                written_backup_names=[],
                progress_callback=notes.append,
            )
        return outputs, notes

    def test_two_disks_are_backed_up_at_once_and_keep_their_order(self) -> None:
        node = _ToolNode(both_running=threading.Barrier(2, timeout=WAIT))

        outputs, notes = self._back_up(node, parallel=2)

        self.assertEqual([output["slot"] for output in outputs], ["SCSI 0:0", "SCSI 0:1"])
        self.assertEqual(sorted(name for name, _path in node.runs), ["lane", "node"])
        self.assertIn("Backing up 2 of the 2 disks of vm at a time", [note.get("message") for note in notes])
        self.assertEqual(notes[-1]["processed_bytes"], 200)

    def test_one_disk_at_a_time_runs_them_in_order_on_the_node(self) -> None:
        node = _ToolNode()

        outputs, _notes = self._back_up(node, parallel=1)

        self.assertEqual(node.runs, [("node", r"C:\VMs\vm\disk0.avhdx"), ("node", r"C:\VMs\vm\disk1.avhdx")])
        self.assertEqual([output["abr_backup_name"] for output in outputs], ["01-disk0.vhdx", "02-disk1.vhdx"])

    def test_the_setting_never_runs_more_lanes_than_disks(self) -> None:
        with patch.dict("os.environ", {"ALTASTOR_HYPERV_PARALLEL_DISKS": "8"}):
            self.assertEqual(disk_lanes.parallel_disks(3), 3)
            self.assertEqual(disk_lanes.parallel_disks(0), 1)


if __name__ == "__main__":
    unittest.main()
