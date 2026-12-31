# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A replica goes back to its checkpoint only when nothing has its disks open, and never stays on an unmerged disk."""

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import patch

from pypsrp.exceptions import WSManFaultError

from python.srv.plugins.hyperv import hyperv_replica
from python.srv.plugins.hyperv.hyperv import HyperVError
from python.srv.plugins.hyperv.hyperv_replica import HyperVReplicaError

CHECKPOINT = "abr-replica-12345678-abcdef12"
BASE = r"D:\r\disk.vhdx"
DIFFERENCING = r"D:\r\disk_1.avhdx"
STATE = {"vm_id": "vm-r", "name": "sql-01-replica", "host": "HV-02", "disks": []}


def _fault(code: int) -> WSManFaultError:
    return WSManFaultError(code, "HV-02", "the operation timed out", None, None, None)


class _Host:
    """Hyper-V with one replica. As the real one, it merges once after a checkpoint is removed, and gives up when a disk
    is in use. Its clock runs while the server waits."""

    def __init__(
        self, *, checkpoints=(CHECKPOINT,), in_use_until: float = 0, failing_merges: int = 0, faults=()
    ) -> None:
        self.now = 0.0
        self.checkpoints = list(checkpoints)
        self.disk = DIFFERENCING
        self.in_use_until = in_use_until
        self.failing_merges = failing_merges
        self.faults = list(faults)
        self.actions: list[tuple[str, float]] = []

    def _run_script(self, name: str, args: dict[str, Any], host: str) -> list[dict[str, Any]]:
        in_use = self.now < self.in_use_until
        if args["action"] == "look":
            if self.faults:
                raise self.faults.pop(0)
            files = [self.disk, BASE] if in_use else []
            return [{"disks": [self.disk], "checkpoints": list(self.checkpoints), "merging": False, "in_use": files}]
        self.actions.append((args["action"], self.now))
        if args["name"] in self.checkpoints:
            self.checkpoints.remove(args["name"])
        if self.failing_merges:
            self.failing_merges -= 1
        elif not in_use and not self.checkpoints:
            self.disk = BASE
        return [{"action": args["action"]}]


class _Kept(list):
    def remove(self, _name: str) -> None:
        """Hyper-V goes on listing the checkpoint."""


class FinishCheckpointTests(unittest.TestCase):
    def _on(self, host: _Host) -> _Host:
        for name, value in (
            ("sleep", lambda seconds: setattr(host, "now", host.now + seconds)),
            ("monotonic", lambda: host.now),
        ):
            patcher = patch.object(hyperv_replica.time, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return host

    def test_a_checkpoint_is_reverted_at_once_when_no_disk_is_in_use(self) -> None:
        host = self._on(_Host())

        hyperv_replica.revert_snapshot(host, STATE, CHECKPOINT, 1800)

        self.assertEqual(host.actions, [("revert", 0.0)])
        self.assertEqual(host.disk, BASE)

    def test_the_revert_waits_until_windows_has_detached_the_disk_of_a_stopped_tool(self) -> None:
        host = self._on(_Host(in_use_until=185))

        hyperv_replica.revert_snapshot(host, STATE, CHECKPOINT, 1800)

        self.assertEqual(host.actions, [("revert", 186.0)])
        self.assertEqual(host.disk, BASE)

    def test_the_checkpoint_of_a_finished_update_waits_as_well(self) -> None:
        host = self._on(_Host(in_use_until=30))

        hyperv_replica.remove_snapshot(host, STATE, CHECKPOINT, 1800)

        self.assertEqual(host.actions, [("remove", 30.0)])
        self.assertEqual(host.disk, BASE)

    def test_a_merge_hyper_v_gave_up_is_started_again(self) -> None:
        host = self._on(_Host(failing_merges=2))

        hyperv_replica.revert_snapshot(host, STATE, CHECKPOINT, 1800)

        self.assertEqual([action for action, _at in host.actions], ["revert", "merge", "merge"])
        self.assertEqual(host.disk, BASE)

    def test_a_replica_an_earlier_run_left_without_a_merge_is_merged(self) -> None:
        host = self._on(_Host(checkpoints=()))

        hyperv_replica.consolidate(host, STATE, "abr-replica-12345678-merge", 1800)

        self.assertEqual([action for action, _at in host.actions], ["merge"])
        self.assertEqual(host.disk, BASE)

    def test_a_host_that_answers_late_is_asked_again(self) -> None:
        host = self._on(_Host(faults=[_fault(hyperv_replica.OPERATION_TIMED_OUT)] * 2))

        hyperv_replica.remove_snapshot(host, STATE, CHECKPOINT, 1800)

        self.assertEqual([action for action, _at in host.actions], ["remove"])
        self.assertEqual(host.disk, BASE)

    def test_another_winrm_fault_is_reported(self) -> None:
        host = self._on(_Host(faults=[_fault(5)]))

        with self.assertRaises(WSManFaultError):
            hyperv_replica.remove_snapshot(host, STATE, CHECKPOINT, 1800)

    def test_a_disk_that_stays_in_use_leaves_the_checkpoint_for_the_next_run(self) -> None:
        host = self._on(_Host(in_use_until=10**6))

        with self.assertRaises(HyperVReplicaError) as caught:
            hyperv_replica.revert_snapshot(host, STATE, CHECKPOINT, 1800)

        self.assertEqual(host.actions, [])
        self.assertEqual(host.checkpoints, [CHECKPOINT])
        self.assertEqual(
            str(caught.exception),
            f"Checkpoint {CHECKPOINT} of sql-01-replica was not reverted within 1800 s: {DIFFERENCING}, {BASE} is still in use on HV-02",
        )

    def test_a_disk_that_is_free_only_at_the_end_still_gets_time_for_its_merge(self) -> None:
        host = self._on(_Host(in_use_until=1799, failing_merges=1))

        hyperv_replica.revert_snapshot(host, STATE, CHECKPOINT, 1800)

        self.assertEqual([action for action, _at in host.actions], ["revert", "merge"])
        self.assertEqual(host.disk, BASE)

    def test_a_checkpoint_hyper_v_does_not_let_go_of_ends_the_wait_too(self) -> None:
        host = self._on(_Host())

        with (
            patch.object(host, "checkpoints", _Kept([CHECKPOINT])),
            self.assertRaisesRegex(HyperVReplicaError, "was not removed within 90 s"),
        ):
            hyperv_replica.remove_snapshot(host, STATE, CHECKPOINT, 90)

        self.assertLess(host.now, 120)

    def test_a_merge_that_never_comes_about_names_a_way_that_works(self) -> None:
        host = self._on(_Host(failing_merges=10**6))

        with self.assertRaises(HyperVReplicaError) as caught:
            hyperv_replica.revert_snapshot(host, STATE, CHECKPOINT, 60)

        self.assertIn(
            f"Hyper-V did not merge {DIFFERENCING} of sql-01-replica within 60 s. The next run tries it again.",
            str(caught.exception),
        )
        self.assertIn(
            "take a checkpoint of the VM in Hyper-V Manager and delete that checkpoint", str(caught.exception)
        )

    def test_a_merge_that_cannot_be_started_is_tried_again_and_its_error_is_told(self) -> None:
        host = self._on(_Host(checkpoints=()))

        with (
            patch.object(hyperv_replica, "_checkpoint", side_effect=self._refusing(host)),
            self.assertRaisesRegex(
                HyperVReplicaError, "within 60 s: PowerShell failed on HV-02: no space. The next run"
            ),
        ):
            hyperv_replica.consolidate(host, STATE, "abr-replica-12345678-merge", 60)

    @staticmethod
    def _refusing(host: _Host):
        def checkpoint(_node: Any, _state: dict[str, Any], action: str, name: str = "") -> dict[str, Any]:
            if action == "merge":
                raise HyperVError("PowerShell failed on HV-02: no space")
            return host._run_script("replica_checkpoint.ps1", {"action": action, "name": name}, "HV-02")[0]

        return checkpoint

    def test_a_checkpoint_that_is_not_on_the_replica_is_not_reverted(self) -> None:
        host = self._on(_Host(checkpoints=()))

        with self.assertRaisesRegex(HyperVReplicaError, f"Checkpoint {CHECKPOINT} is not on sql-01-replica"):
            hyperv_replica.revert_snapshot(host, STATE, CHECKPOINT, 1800)
        self.assertEqual(host.actions, [])

    def test_a_checkpoint_somebody_else_took_is_left_alone(self) -> None:
        host = self._on(_Host(checkpoints=(CHECKPOINT, "before the upgrade")))

        hyperv_replica.revert_snapshot(host, STATE, CHECKPOINT, 1800)

        self.assertEqual(host.actions, [("revert", 0.0)])
        self.assertEqual(host.checkpoints, ["before the upgrade"])


ORPHAN = r"D:\r\disk_0F86B3DA-C3E9-4636-A82C-2A2B5846F3E8.avhdx"
MERGED = {**STATE, "powered_on": False, "snapshots": [], "disks": [{"path": BASE}]}


class _Cluster:
    def __init__(self, *, found=(ORPHAN,), used=None, locked=()) -> None:
        self.nodes = ["HV-01", "HV-02"]
        self.found = found
        self.used = {"HV-01": [], "HV-02": [BASE.lower()], **(used or {})}
        self.locked = list(locked)
        self.removed: list[str] = []

    def _run_script(self, name: str, args: dict[str, Any], host: str) -> list[dict[str, Any]]:
        if args.get("vm_id"):
            return [{"path": path} for path in self.found]
        answer = self.used[host]
        if isinstance(answer, Exception):
            raise answer
        return [{"used": answer}]

    def remove_files(self, host: str, paths: list[str]) -> list[str]:
        self.removed += [path for path in paths if path not in self.locked]
        return self.locked


class UnusedDiskTests(unittest.TestCase):
    def test_the_disk_a_failed_revert_left_is_removed(self) -> None:
        cluster = _Cluster()

        self.assertEqual(hyperv_replica.remove_unused_disks(cluster, MERGED), ([ORPHAN], []))
        self.assertEqual(cluster.removed, [ORPHAN])

    def test_a_disk_a_vm_of_another_node_uses_stays(self) -> None:
        cluster = _Cluster(used={"HV-01": [ORPHAN.lower()]})

        self.assertEqual(hyperv_replica.remove_unused_disks(cluster, MERGED), ([], []))
        self.assertEqual(cluster.removed, [])

    def test_nothing_is_removed_while_a_node_does_not_answer(self) -> None:
        cluster = _Cluster(used={"HV-01": HyperVError("PowerShell failed on HV-01")})

        with self.assertRaises(HyperVError):
            hyperv_replica.remove_unused_disks(cluster, MERGED)
        self.assertEqual(cluster.removed, [])

    def test_a_replica_that_runs_or_has_a_checkpoint_is_left_alone(self) -> None:
        for change in (
            {"powered_on": True},
            {"snapshots": ["before the upgrade"]},
            {"disks": [{"path": DIFFERENCING}]},
        ):
            with self.subTest(change=change):
                cluster = _Cluster()

                self.assertEqual(hyperv_replica.remove_unused_disks(cluster, {**MERGED, **change}), ([], []))
                self.assertEqual(cluster.removed, [])

    def test_a_file_that_cannot_be_deleted_is_told(self) -> None:
        self.assertEqual(hyperv_replica.remove_unused_disks(_Cluster(locked=[ORPHAN]), MERGED), ([], [ORPHAN]))


if __name__ == "__main__":
    unittest.main()
