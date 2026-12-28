# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import subprocess
import threading
import time
import types
import unittest
from unittest.mock import patch

from python.srv.core.subprocess_util import ProcessCancelled
from python.srv.plugins.vcenter import disk_lanes, vcenter_backup
from python.srv.plugins.vcenter.vcenter import ACCESS_LOCK_METHOD, VCenterNode

WAIT = 10


def limits(**values: int):
    return patch.dict("os.environ", {f"ALTASTOR_VSPHERE_{name.upper()}": str(value) for name, value in values.items()})


def never() -> bool:
    return False


class LanesTests(unittest.TestCase):
    def test_the_results_keep_the_order_of_the_disks(self) -> None:
        second_ended = threading.Event()

        def work(item: int, _halted) -> int:
            if item == 1:
                self.assertTrue(second_ended.wait(WAIT))
            if item == 2:
                second_ended.set()
            return item * 10

        self.assertEqual(disk_lanes.run_in_lanes([1, 2, 3], work, lanes=2), [10, 20, 30])

    def test_no_more_disks_run_than_there_are_lanes(self) -> None:
        lock, running, most = threading.Lock(), [0], [0]

        def work(_item: int, _halted) -> None:
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(0.02)
            with lock:
                running[0] -= 1

        disk_lanes.run_in_lanes(list(range(6)), work, lanes=2)

        self.assertEqual(most[0], 2)

    def test_the_first_failure_halts_the_others_and_is_the_one_raised(self) -> None:
        both, begun = threading.Barrier(2), []

        def work(item: int, halted) -> None:
            begun.append(item)
            both.wait(WAIT)
            if item == 2:
                raise ValueError("disk 2 failed")
            while not halted():
                time.sleep(0.01)
            raise ProcessCancelled("cancellation requested")

        with self.assertRaisesRegex(ValueError, "disk 2 failed"):
            disk_lanes.run_in_lanes([1, 2, 3, 4], work, lanes=2)

        self.assertEqual(sorted(begun), [1, 2])

    def test_one_lane_works_in_the_calling_thread_and_ends_at_the_first_failure(self) -> None:
        begun = []

        def work(item: int, halted) -> None:
            begun.append((item, threading.current_thread() is threading.main_thread(), halted()))
            if item == 2:
                raise ValueError("disk 2 failed")

        with self.assertRaises(ValueError):
            disk_lanes.run_in_lanes([1, 2, 3], work, lanes=1)

        self.assertEqual(begun, [(1, True, False), (2, True, False)])

    def test_the_settings_give_the_number_of_disks(self) -> None:
        with limits(parallel_disks=3, disks_per_server=0), patch.object(disk_lanes.os, "cpu_count", return_value=8):
            self.assertEqual([disk_lanes.parallel_disks(count) for count in (0, 1, 2, 5)], [1, 1, 2, 3])
            self.assertEqual(disk_lanes.disks_per_server(), 8)
            with patch.dict("os.environ", {"BACKUP_WORKER_COUNT": "2"}):
                self.assertEqual(disk_lanes.disks_at_once(), 6)
        with limits(parallel_disks=2, disks_per_server=3):
            self.assertEqual(disk_lanes.disks_per_server(), 3)


class SlotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(disk_lanes, "TURN_POLL_SECONDS", 0.02))
        self.slots = disk_lanes.DiskSlots()
        self.release: dict[str, threading.Event] = {}
        self.took: list[str] = []
        self.told: list[tuple[str, str]] = []
        self.threads: list[threading.Thread] = []
        self.addCleanup(self._end)

    def _end(self) -> None:
        for event in self.release.values():
            event.set()
        for thread in self.threads:
            thread.join(WAIT)

    def _start(self, name: str, datastore: str) -> None:
        self.release[name] = threading.Event()

        def run() -> None:
            with self.slots.taken(("vc", datastore), never, lambda reason: self.told.append((name, reason))):
                self.took.append(name)
                self.release[name].wait(WAIT)

        self.threads.append(threading.Thread(target=run))
        self.threads[-1].start()
        self._until(lambda: name in self.took or any(name == told for told, _reason in self.told))

    def _until(self, condition) -> None:
        deadline = time.monotonic() + WAIT
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)

    def test_a_disk_waits_while_its_datastore_is_at_the_limit_and_others_pass_it(self) -> None:
        with limits(disks_per_datastore=1, disks_per_server=8):
            self._start("a", "ds-1")
            self._start("b", "ds-1")
            self._start("c", "ds-2")

            self.assertEqual(self.took, ["a", "c"])
            self.assertEqual(self.told, [("b", "1 disk(s) already move on datastore ds-1")])
            self.release["a"].set()
            self._until(lambda: "b" in self.took)

    def test_the_disks_that_wait_for_the_server_go_in_the_order_they_came(self) -> None:
        with limits(disks_per_datastore=8, disks_per_server=1):
            for name in "abc":
                self._start(name, "ds-1")

            self.assertEqual(self.took, ["a"])
            self.assertEqual(self.told[0], ("b", "1 disk(s) already move through this server"))
            self.release["a"].set()
            self._until(lambda: len(self.took) == 2)
            self.release["b"].set()
            self._until(lambda: len(self.took) == 3)
            self.assertEqual(self.took, ["a", "b", "c"])

    def test_a_stop_ends_the_wait_and_leaves_no_place_taken(self) -> None:
        with limits(disks_per_datastore=1, disks_per_server=8):
            with self.slots.taken(("vc", "ds-1"), never):
                with self.assertRaises(ProcessCancelled):
                    with self.slots.taken(("vc", "ds-1"), lambda: True):
                        self.fail("the disk had no place")
            with self.slots.taken(("vc", "ds-1"), lambda: True):
                self.assertEqual(self.slots._waiting, [])
            self.assertEqual(self.slots._running.total(), 0)

    def test_the_first_disk_of_a_restore_does_not_wait_and_its_next_one_does(self) -> None:
        with limits(disks_per_datastore=1, disks_per_server=1):
            restore = object()
            with self.slots.taken(("vc", "ds-1"), never), self.slots.taken(("vc", "ds-1"), never, restore=restore):
                self.assertEqual(self.slots._running.total(), 2)
                with self.assertRaises(ProcessCancelled):
                    with self.slots.taken(("vc", "ds-1"), lambda: True, restore=restore):
                        self.fail("the second disk of the restore had no place")
                with self.slots.taken(("vc", "ds-1"), never, restore=object()):
                    self.assertEqual(self.slots._running.total(), 3)
            self.assertEqual((self.slots._running.total(), self.slots._by_restore.total()), (0, 0))

    def test_a_failed_disk_gives_its_place_back(self) -> None:
        with limits(disks_per_datastore=1, disks_per_server=1):
            with self.assertRaises(ValueError):
                with self.slots.taken(("vc", "ds-1"), never):
                    raise ValueError("the tool failed")
            with self.slots.taken(("vc", "ds-1"), never):
                self.assertEqual(self.slots._running.total(), 1)


class SharedVmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(disk_lanes, "TURN_POLL_SECONDS", 0.02))
        self.calls: list[str] = []
        self.shared = disk_lanes.SharedVm(lambda: self.calls.append("hold"), lambda: self.calls.append("release"))

    def test_the_next_tool_of_a_vm_starts_once_the_one_before_it_has_opened_its_disk(self) -> None:
        started = threading.Event()

        def second() -> None:
            with self.shared.run(never) as opened:
                started.set()
                opened()

        with self.shared.run(never) as opened:
            thread = threading.Thread(target=second)
            thread.start()
            self.assertFalse(started.wait(0.2))
            opened()
            self.assertTrue(started.wait(WAIT))
            thread.join(WAIT)

    def test_the_block_is_taken_again_when_a_disk_ends_beside_another_and_lifted_at_the_end(self) -> None:
        with self.shared.run(never) as opened:
            opened()
            with self.shared.run(never) as second_opened:
                second_opened()
            self.assertEqual(self.calls, ["hold"])
        self.assertEqual(self.calls, ["hold"])

        self.shared.settle()

        self.assertEqual(self.calls, ["hold", "release"])

    def test_the_block_is_not_taken_again_while_the_next_tool_opens_its_disk(self) -> None:
        second_begun, go_on = threading.Event(), threading.Event()

        def second() -> None:
            with self.shared.run(never) as opened:
                second_begun.set()
                go_on.wait(WAIT)
                self.calls.append("opened")
                opened()
                opened()

        with self.shared.run(never) as opened:
            thread = threading.Thread(target=second)
            thread.start()
            opened()
            self.assertTrue(second_begun.wait(WAIT))
        self.assertEqual(self.calls, [])

        go_on.set()
        thread.join(WAIT)

        self.assertEqual(self.calls, ["opened", "hold"])

    def test_disks_that_run_one_after_another_leave_the_block_to_the_tool(self) -> None:
        for _ in range(3):
            with self.shared.run(never) as opened:
                opened()
        self.shared.settle()

        self.assertEqual(self.calls, [])

    def test_a_vcenter_that_refuses_the_block_does_not_fail_the_disks(self) -> None:
        def refuse() -> None:
            raise RuntimeError("no permission")

        shared = disk_lanes.SharedVm(refuse, refuse)
        with self.assertLogs(disk_lanes.logger, "WARNING") as logs:
            with shared.run(never) as opened:
                opened()
                with shared.run(never):
                    pass
            shared.settle()

        self.assertEqual(len(logs.output), 2)

    def test_a_stop_ends_the_wait_for_the_tool_before(self) -> None:
        with self.shared.run(never):
            with self.assertRaises(ProcessCancelled):
                with self.shared.run(lambda: True):
                    self.fail("the tool before it had not opened its disk")

    def test_a_tool_that_reports_nothing_holds_the_next_one_for_a_limited_time(self) -> None:
        with patch.object(disk_lanes, "OPENING_SECONDS", 0.05), self.shared.run(never):
            with self.shared.run(never):
                self.assertEqual(self.shared._running, 2)


class ProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shown: list[dict] = []
        self.meter = disk_lanes.DisksProgress(self.shown.append, base=25, end=85, count=2, summed=("processed_bytes",))
        self.first, self.second = self.meter.disk(1, 25), self.meter.disk(2, 55)

    def test_the_session_shows_the_progress_of_both_disks(self) -> None:
        self.first({"progress": 35, "processed_bytes": 10, "message": "Backing up disk 1/2: 35%", "log_entry": False})
        self.second({"progress": 60, "processed_bytes": 7, "message": "Backing up disk 2/2: 16%", "log_entry": False})

        self.assertEqual(self.shown[-1]["progress"], 40)
        self.assertEqual(self.shown[-1]["processed_bytes"], 17)
        self.assertEqual(self.shown[-1]["message"], "Backing up disk 1/2: 35%, disk 2/2: 16%")

    def test_a_disk_that_ended_leaves_the_live_message_and_keeps_its_share(self) -> None:
        self.first({"progress": 35, "message": "Backing up disk 1/2: 35%", "log_entry": False})
        self.first({"progress": 55, "processed_bytes": 20, "message": "Stored disk 1/2 to repository"})
        self.second({"progress": 70, "processed_bytes": 5, "message": "Backing up disk 2/2: 50%", "log_entry": False})

        self.assertEqual(self.shown[1]["message"], "Stored disk 1/2 to repository")
        self.assertEqual(self.shown[-1]["message"], "Backing up disk 2/2: 50%")
        self.assertEqual((self.shown[-1]["progress"], self.shown[-1]["processed_bytes"]), (70, 25))

    def test_many_disks_never_pass_the_end_of_the_transfer(self) -> None:
        meter = disk_lanes.DisksProgress(self.shown.append, base=25, end=85, count=120, summed=())
        for index in range(1, 121):
            meter.disk(index, 40)({"progress": 41, "message": "Stored"})

        self.assertEqual(self.shown[-1]["progress"], 85)

    def test_other_fields_pass_unchanged_and_no_callback_stays_none(self) -> None:
        note = {"stage": "transfer", "message": "Disk 2/2 waits for its turn"}
        self.second(note)

        self.assertEqual(self.shown, [note])
        self.assertIsNone(disk_lanes.DisksProgress(None, base=25, end=85, count=2, summed=()).disk(1, 25))


class ToolRunTests(unittest.TestCase):
    COMMAND = ("abr-vmdk-tool", "backup", "--host", "vc.local", "--vmdk", "[ds-1] vm/vm.vmdk")

    def test_only_a_backup_waits_with_its_first_disk(self) -> None:
        for run, waits in (("backup", True), ("restore", False), ("update", False)):
            with self.subTest(run=run), limits(disks_per_server=1), patch.object(disk_lanes, "TURN_POLL_SECONDS", 0.02):
                events: list[dict] = []
                with disk_lanes.DISK_SLOTS.taken(("vc.local", "ds-1"), never):

                    def call() -> None:
                        self._run("", run=run, progress=events.append, should_cancel=lambda: len(events) > 0)

                    if waits:
                        with self.assertRaises(ProcessCancelled):
                            call()
                    else:
                        call()
                self.assertEqual(len(events), 1 if waits else 0)

    def _run(self, stderr: str, shared_vm=None, run="backup", progress=None, should_cancel=None):
        def tool(command, **kwargs):
            kwargs["on_progress"](10, 3)
            return subprocess.CompletedProcess(command, 0, "", stderr)

        return vcenter_backup._run_watched_disk_tool(
            list(self.COMMAND),
            data_host="esx",
            disk_label="disk 1/2",
            datastore_path="[ds-1] vm/vm.vmdk",
            progress_callback=progress,
            run=run,
            should_cancel=should_cancel,
            runner=tool,
            shared_vm=shared_vm,
        )

    def test_the_place_of_a_disk_is_its_server_and_datastore(self) -> None:
        self.assertEqual(vcenter_backup._disk_place(list(self.COMMAND), "[ds 1] vm/vm.vmdk"), ("vc.local", "ds 1"))
        self.assertEqual(vcenter_backup._disk_place(["tool", "backup"], ""), ("", ""))

    def test_the_lock_of_the_disk_beside_it_is_not_reported_as_left_behind(self) -> None:
        text = vcenter_backup._ACCESS_LOCK_WARNING + "Error: something else\n"
        shared = disk_lanes.SharedVm(lambda: None, lambda: None)

        self.assertEqual(self._run(text, shared).stderr, "Error: something else\n")
        self.assertEqual(self._run(text).stderr, text)

    def test_the_time_of_a_disk_allows_for_those_that_share_the_link(self) -> None:
        with patch.dict("os.environ", {"BACKUPSERVER_VCENTER_MIN_TRANSFER_MBPS": "10", "BACKUP_WORKER_COUNT": "4"}):
            with limits(parallel_disks=1, disks_per_server=1):
                alone = vcenter_backup._shared_timeout_seconds(900, 100)
            with limits(parallel_disks=2, disks_per_server=4):
                shared = vcenter_backup._shared_timeout_seconds(900, 100)
                self.assertEqual(vcenter_backup._shared_timeout_seconds(900, None), 900)

        self.assertEqual(alone, vcenter_backup._disk_timeout_seconds(900, 100))
        self.assertEqual(shared, vcenter_backup._disk_timeout_seconds(900, 400))


class LostWhileOpeningTests(unittest.TestCase):
    LOST = "Error: failed to open disk '[ds-1] vm/vm.vmdk': The TCP connection was lost\n"

    def setUp(self) -> None:
        self.enterContext(patch.object(vcenter_backup, "_OPEN_CONNECTION_RETRY_SECONDS", 0.01))

    def _run(self, *answers: str, run: str = "backup", shared_vm=None, should_cancel=None) -> tuple[subprocess.CompletedProcess, int]:
        left, started = list(answers), []

        def tool(command, **_kwargs):
            started.append(command)
            text = left.pop(0)
            return subprocess.CompletedProcess(command, 1 if text else 0, "", text)

        ended = vcenter_backup._run_watched_disk_tool(
            list(ToolRunTests.COMMAND),
            data_host="esx",
            disk_label="disk 1/2",
            datastore_path="[ds-1] vm/vm.vmdk",
            progress_callback=None,
            run=run,
            should_cancel=should_cancel,
            runner=tool,
            shared_vm=shared_vm,
        )
        return ended, len(started)

    def test_the_disk_is_opened_again(self) -> None:
        for run in ("backup", "restore", "update"):
            with self.subTest(run=run):
                ended, runs = self._run(self.LOST, "", run=run)
                self.assertEqual((ended.returncode, runs), (0, 2))

    def test_a_connection_that_stays_lost_fails_as_before(self) -> None:
        ended, runs = self._run(self.LOST, self.LOST, self.LOST)
        self.assertEqual((ended.returncode, ended.stderr, runs), (1, self.LOST, 3))

    def test_other_failures_are_not_tried_again(self) -> None:
        for text in (
            "Error: failed to read disk '[ds-1] vm/vm.vmdk': The TCP connection was lost",
            "Error: failed to open disk '[ds-1] vm/vm.vmdk': The server refused connection",
            "Error: failed to open disk '[ds-1] vm/vm.vmdk': You do not have access rights to this file",
        ):
            with self.subTest(text=text):
                self.assertEqual(self._run(text)[1], 1)

    def test_a_stop_ends_the_wait(self) -> None:
        with self.assertRaises(ProcessCancelled):
            self._run(self.LOST, "", should_cancel=lambda: True)

    def test_the_other_disks_of_the_vm_keep_their_turns_and_the_block(self) -> None:
        held: list[str] = []
        shared = disk_lanes.SharedVm(lambda: held.append("held"), lambda: held.append("released"))
        with shared.run(never) as opened:
            opened()
            self.assertEqual(self._run(self.LOST, "", shared_vm=shared)[1], 2)
        shared.settle()

        self.assertEqual(held[-1], "released")
        self.assertEqual((shared._running, shared._opening), (0, 0))
        self.assertEqual(disk_lanes.DISK_SLOTS._running.total(), 0)


class RelocationBlockTests(unittest.TestCase):
    def _block(self, *, disabled: tuple[str, ...] = (), api_type: str = "VirtualCenter", status: int = 200):
        requests: list[str] = []
        response = types.SimpleNamespace(status=status, read=lambda: b"<faultstring>not allowed</faultstring>")
        connection = types.SimpleNamespace(
            request=lambda verb, path, body, headers: requests.append(body.decode()), getresponse=lambda: response
        )
        stub = types.SimpleNamespace(
            cookie="c", versionId="urn:vim25/8.0", path="/sdk", GetConnection=lambda: connection, ReturnConnection=lambda c: None
        )
        content = types.SimpleNamespace(
            about=types.SimpleNamespace(apiType=api_type), authorizationManager=types.SimpleNamespace(_moId="AuthorizationManager")
        )
        node = VCenterNode("vc.local", "user", "placeholder")
        node.si = types.SimpleNamespace(_stub=stub, RetrieveContent=lambda: content)
        vm = types.SimpleNamespace(disabledMethod=list(disabled), _wsdlName="VirtualMachine", _moId="vm-1")
        with patch.object(node, "_vm_object", return_value=vm):
            node.block_relocation("vm-1")
        return requests

    def test_the_block_is_the_tools_own_and_ends_with_the_session(self) -> None:
        [body] = self._block()

        self.assertIn("<DisableMethods ", body)
        self.assertIn('<entity type="VirtualMachine">vm-1</entity>', body)
        self.assertIn(f"<method>{ACCESS_LOCK_METHOD}</method>", body)
        self.assertIn("<sourceId>abr-vmdk-tool</sourceId><sessionScope>true</sessionScope>", body)

    def test_a_vm_that_is_still_blocked_and_a_direct_esxi_host_are_left_alone(self) -> None:
        self.assertEqual(self._block(disabled=(ACCESS_LOCK_METHOD,)), [])
        self.assertEqual(self._block(api_type="HostAgent"), [])

    def test_a_refusal_names_what_vcenter_said(self) -> None:
        with self.assertRaisesRegex(RuntimeError, f"refused to disable {ACCESS_LOCK_METHOD}: not allowed"):
            self._block(status=500)


if __name__ == "__main__":
    unittest.main()
