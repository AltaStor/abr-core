# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from python.srv.core import subprocess_util
from python.srv.core.subprocess_util import DataPathStalled, _StallWatch, run_capped
from python.srv.core.tcp_counters import process_tcp_bytes
from python.srv.plugins.vcenter import vcenter_backup, vcenter_restore

MOVES_THEN_STOPS = "import sys, time\nsys.stdout.write('x' * 200000); sys.stdout.flush()\ntime.sleep(30)\n"
KEEPS_MOVING = (
    "import sys, time\n"
    "for _ in range(25):\n"
    "    sys.stdout.write('y' * 200000); sys.stdout.flush(); time.sleep(0.1)\n"
)


class StallWatchTests(unittest.TestCase):
    def test_a_mover_that_stops_moving_data_is_stopped_and_reported(self) -> None:
        started = time.monotonic()

        with self.assertRaises(DataPathStalled) as caught:
            run_capped([sys.executable, "-c", MOVES_THEN_STOPS], stall_seconds=1.5, progress_poll_seconds=0.1, nice=False)

        self.assertLess(time.monotonic() - started, 10)
        self.assertGreaterEqual(caught.exception.idle_seconds, 1.5)

    def test_waiting_is_announced_before_the_mover_is_given_up(self) -> None:
        notices: list[float] = []

        with patch.object(subprocess_util, "DATA_PATH_NOTICE_SECONDS", 0.5), self.assertRaises(DataPathStalled):
            run_capped(
                [sys.executable, "-c", MOVES_THEN_STOPS],
                stall_seconds=1.8,
                on_stall=notices.append,
                progress_poll_seconds=0.1,
                nice=False,
            )

        self.assertGreaterEqual(len(notices), 2)
        self.assertTrue(all(0.5 <= idle < 1.8 for idle in notices), notices)

    def test_a_mover_that_keeps_moving_data_runs_to_the_end(self) -> None:
        completed = run_capped([sys.executable, "-c", KEEPS_MOVING], stall_seconds=1.0, progress_poll_seconds=0.1, nice=False)

        self.assertEqual(completed.returncode, 0)

    def test_a_mover_that_only_reports_percentages_is_moving(self) -> None:
        percents = "import time\nfor done in range(25):\n    print(f'{done}%', flush=True); time.sleep(0.1)\n"

        completed = run_capped(
            [sys.executable, "-c", percents],
            stall_seconds=1.0,
            on_progress=lambda _percent, _block: None,
            progress_poll_seconds=0.1,
            nice=False,
        )

        self.assertEqual(completed.returncode, 0)

    def test_without_a_stall_limit_a_quiet_process_is_left_alone(self) -> None:
        completed = run_capped([sys.executable, "-c", "import time; time.sleep(1.5)"], nice=False)

        self.assertEqual(completed.returncode, 0)


class WaitForStorageTests(unittest.TestCase):
    """What a quiet data mover waits for, second by second: "host" for the ESXi host, "share" for the repository."""

    def _watch(self, waits: list[str], *, moves: tuple[int, ...] = ()) -> tuple[DataPathStalled | None, dict[str, list[int]]]:
        now, notices = [0], {"host": [], "share": []}

        def bytes_moved(_pid) -> int:
            return 10**6 * sum(second <= now[0] for second in moves)

        with (
            patch.object(subprocess_util.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(subprocess_util, "_process_io_bytes", side_effect=bytes_moved),
            patch.object(subprocess_util, "process_tcp_bytes", return_value=None),
            patch.object(subprocess_util, "_waits_for_storage", side_effect=lambda _pid: waits[now[0] - 1] == "share"),
        ):
            watch = _StallWatch(
                1, 180, lambda idle: notices["host"].append(int(idle)), 900, lambda idle: notices["share"].append(int(idle))
            )
            for now[0] in range(1, len(waits) + 1):
                try:
                    watch.check()
                except DataPathStalled as exc:
                    return exc, notices
        return None, notices

    def test_a_slow_share_gets_longer_than_the_host(self) -> None:
        stalled, notices = self._watch(["share"] * 800)

        self.assertIsNone(stalled)
        self.assertEqual(notices["host"], [])
        self.assertEqual(notices["share"][:3], [30, 60, 90])

    def test_a_share_that_never_answers_is_given_up_and_blamed(self) -> None:
        stalled, _ = self._watch(["share"] * 1000)

        self.assertEqual((stalled.idle_seconds, stalled.on_storage), (900, True))

    def test_a_silent_host_is_still_noticed_as_soon_as_before(self) -> None:
        stalled, notices = self._watch(["host"] * 1000)

        self.assertEqual((stalled.idle_seconds, stalled.on_storage), (180, False))
        self.assertEqual(notices, {"host": [30, 60, 90, 120, 150], "share": []})

    def test_the_time_spent_on_the_share_does_not_count_against_the_host(self) -> None:
        self.assertIsNone(self._watch(["host"] * 100 + ["share"] * 600 + ["host"] * 79)[0])

    def test_a_share_that_comes_and_goes_without_taking_data_is_given_up(self) -> None:
        stalled, _ = self._watch((["share"] * 20 + ["host"]) * 100)

        self.assertEqual((stalled.idle_seconds, stalled.on_storage), (900, True))

    def test_data_that_moves_starts_both_waits_again(self) -> None:
        stalled, _ = self._watch(["host"] * 170 + ["share"] * 890 + ["host"] * 170 + ["share"] * 890, moves=(1060,))

        self.assertIsNone(stalled)


class WhatAProcessWaitsForTests(unittest.TestCase):
    """Real processes that stand still. A named pipe that nobody writes to stands for a file on a share that is away."""

    def _waits_for_storage(self, script: str) -> bool:
        process = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE)
        with process:
            try:
                process.stdout.readline()
                time.sleep(0.2)
                self.assertIsNone(process.poll(), "the process has to stand still, not to end")
                return subprocess_util._waits_for_storage(process.pid)
            finally:
                process.kill()

    def test_a_process_that_waits_for_a_file_waits_for_the_storage(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            pipe = os.path.join(folder, "file")
            os.mkfifo(pipe)
            script = f"import os; file = os.open({pipe!r}, os.O_RDWR); print(flush=True); os.read(file, 1)"

            self.assertTrue(self._waits_for_storage(script))

    def test_a_process_that_waits_for_the_network_or_for_time_does_not(self) -> None:
        for wait in ("one.recv(1)", "os.read(one.fileno(), 1)", "time.sleep(60)"):
            with self.subTest(wait):
                script = f"import os, socket, time; one, other = socket.socketpair(); print(flush=True); {wait}"

                self.assertFalse(self._waits_for_storage(script))

    def test_one_thread_that_waits_for_a_file_is_enough(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            pipe = os.path.join(folder, "file")
            os.mkfifo(pipe)
            script = (
                "import os, threading, time\n"
                f"file = os.open({pipe!r}, os.O_RDWR)\n"
                "threading.Thread(target=os.read, args=(file, 1), daemon=True).start()\n"
                "print(flush=True); time.sleep(60)\n"
            )

            self.assertTrue(self._waits_for_storage(script))

    def test_a_process_that_is_gone_waits_for_nothing(self) -> None:
        self.assertFalse(subprocess_util._waits_for_storage(2**22 + 1))


class HeldProcessTests(unittest.TestCase):
    def test_a_killed_process_that_the_kernel_holds_is_not_waited_for_without_end(self) -> None:
        held = unittest.mock.Mock(pid=42)
        held.wait.side_effect = subprocess.TimeoutExpired("abr-vmdk-tool", 1)

        with self.assertLogs(subprocess_util.logger, "WARNING") as logs:
            subprocess_util._end_process(held, 5)

        held.kill.assert_called_once_with()
        self.assertTrue(all(call.kwargs["timeout"] for call in held.wait.call_args_list))
        self.assertIn("Process 42 was killed, but a file system of this server still holds it", logs.output[0])


class VCenterDataPathTests(unittest.TestCase):
    def _run(self, side_effect, command=("abr-vmdk-tool", "backup"), **options):
        events: list[dict] = []
        with patch.object(vcenter_backup, "run_capped", side_effect=side_effect) as run, patch.object(
            vcenter_backup, "env_int", return_value=180
        ):
            try:
                result = vcenter_backup._run_watched_disk_tool(
                    list(command),
                    data_host="198.51.100.52",
                    disk_label="disk 1/5",
                    datastore_path="[ds] vm/vm.vmdk",
                    progress_callback=events.append,
                    check=False,
                    **options,
                )
            except vcenter_backup.VCenterBackupError as exc:
                result = exc
        return run, events, result

    def test_a_lost_data_path_names_the_host_and_the_disk(self) -> None:
        _, _, error = self._run(DataPathStalled(181.0, stderr="Disk opened using transport mode 'nbdssl'"))

        self.assertIsInstance(error, vcenter_backup.VCenterBackupError)
        self.assertEqual(
            str(error),
            "Lost the connection to ESXi host 198.51.100.52 while backing up disk 1/5 ([ds] vm/vm.vmdk): no data "
            "reached the backup server for 181s, so the backup was stopped. Check the network between the backup "
            "server and the host",
        )

    def test_the_watch_reports_waiting_into_the_session(self) -> None:
        def stall_once(command, *, stall_seconds, on_stall, **kwargs):
            on_stall(30.4)
            return done

        done = subprocess.CompletedProcess([], 0, "", "")
        run, events, result = self._run(stall_once)

        self.assertIs(result, done)
        self.assertEqual(run.call_args.kwargs["stall_seconds"], 180)
        self.assertEqual(events[-1]["message"], "No data from ESXi host 198.51.100.52 for 30s while backing up disk 1/5; waiting up to 180s for the connection to come back")
        self.assertNotIn("progress", events[-1])

    def test_a_silent_repository_is_named_and_the_host_is_not(self) -> None:
        def stall(command, *, on_storage_stall, **kwargs):
            on_storage_stall(60.2)
            raise DataPathStalled(900.7, on_storage=True)

        run, events, error = self._run(stall, repository={"id": "repo-1", "name": "Old NAS"}, storage_stall_seconds=900)

        self.assertEqual(run.call_args.kwargs["storage_stall_seconds"], 900)
        self.assertEqual(
            events[-1]["message"], "Repository Old NAS has not answered for 60s while backing up disk 1/5; waiting up to 900s for it"
        )
        self.assertEqual(
            str(error),
            "Repository Old NAS did not answer for 900s while backing up disk 1/5 ([ds] vm/vm.vmdk), so the backup was "
            "stopped. Check the storage that holds it and the network to it",
        )

    def test_over_hotadd_the_attached_disk_may_be_the_one_that_is_silent(self) -> None:
        command = ["abr-vmdk-tool", "backup", "--transport", "hotadd"]

        _, _, error = self._run(DataPathStalled(900.0, on_storage=True), command, repository={"name": "Old NAS"})

        self.assertIn("Repository Old NAS, or a disk attached to this server, did not answer for 900s", str(error))


RECEIVES_ONLY = """
import socket, sys
connection = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
while connection.recv(65536):
    pass
"""


class NetworkDataTests(unittest.TestCase):
    """A data mover that uses libcurl, as for S3, sends and receives in a way /proc/<pid>/io does not count."""

    def _serve(self, seconds_of_data: float, seconds_open: float) -> int:
        listener = socket.create_server(("127.0.0.1", 0))
        done = threading.Event()

        def serve() -> None:
            connection, _ = listener.accept()
            with connection:
                started = time.monotonic()
                while (passed := time.monotonic() - started) < seconds_open and not done.wait(0.05):
                    if passed < seconds_of_data:
                        try:
                            connection.sendall(b"x" * 65536)
                        except OSError:
                            return

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        # Cleanups run last in, first out: the thread ends with its test, also when nothing ever connected
        self.addCleanup(thread.join, 10)
        self.addCleanup(listener.close)
        self.addCleanup(listener.shutdown, socket.SHUT_RDWR)
        self.addCleanup(done.set)
        return listener.getsockname()[1]

    def _run(self, port: int):
        return run_capped(
            [sys.executable, "-c", RECEIVES_ONLY, str(port)], stall_seconds=1.0, progress_poll_seconds=0.1, nice=False
        )

    def test_a_process_that_only_receives_is_not_stalled(self) -> None:
        self.assertEqual(self._run(self._serve(2.5, 2.5)).returncode, 0)

    def test_a_connection_that_goes_quiet_is_stalled(self) -> None:
        with self.assertRaises(DataPathStalled):
            self._run(self._serve(0.5, 20))

    def test_the_kernel_counts_what_each_connection_carried(self) -> None:
        listener = socket.create_server(("127.0.0.1", 0))
        with listener, socket.create_connection(listener.getsockname()) as sender:
            receiver, _ = listener.accept()
            with receiver:
                sender.sendall(b"x" * 5000)
                while len(receiver.recv(8192, socket.MSG_PEEK)) < 5000:
                    time.sleep(0.01)
                counted = process_tcp_bytes(os.getpid())

                self.assertEqual(counted[os.fstat(receiver.fileno()).st_ino], 5000)

    def test_a_process_that_is_gone_has_no_count(self) -> None:
        self.assertIsNone(process_tcp_bytes(2**22 + 1))


class StalledRestoreTests(unittest.TestCase):
    def test_a_stalled_restore_names_the_disk_the_host_and_the_repository(self) -> None:
        def stall(command, *, stall_seconds, on_stall, **kwargs):
            self.assertEqual(stall_seconds, 180)
            on_stall(30.4)
            raise DataPathStalled(181.0)

        events: list[dict] = []
        with patch.object(vcenter_restore, "run_capped", side_effect=stall), self.assertRaises(
            vcenter_backup.VCenterBackupError
        ) as caught:
            vcenter_restore._run_restore_layer(
                ["abr-vmdk-tool", "restore"],
                data_host="esx-01.local",
                disk_label="disk 1/2",
                datastore_path="[ds] vm/vm.vmdk",
                progress_callback=events.append,
            )

        self.assertEqual(
            events[0]["message"],
            "No data to ESXi host esx-01.local for 30s while restoring disk 1/2; waiting up to 180s for the connection "
            "to come back",
        )
        self.assertEqual(
            str(caught.exception),
            "No data moved for 181s while restoring disk 1/2 ([ds] vm/vm.vmdk), so the restore was stopped. Check the "
            "network between the backup server and ESXi host esx-01.local, and the repository",
        )


class LostConnectionMessageTests(unittest.TestCase):
    def test_the_cleanup_line_names_a_vsphere_fault_by_its_message(self) -> None:
        from pyVmomi import vim

        self.assertEqual(
            vcenter_backup._cleanup_message(vim.fault.InvalidLogin(msg="Cannot complete login due to an incorrect user name or password.")),
            "The backup failed (Cannot complete login due to an incorrect user name or password); cleaning up before the session ends",
        )
        self.assertEqual(
            vcenter_backup._cleanup_message(vim.fault.HostConnectFault()),
            "The backup failed (vim.fault.HostConnectFault); cleaning up before the session ends",
        )

    def test_the_cleanup_line_carries_the_first_line_of_the_failure(self) -> None:
        self.assertEqual(
            vcenter_backup._cleanup_message(RuntimeError("Lost the connection to ESXi host 198.51.100.52.\nmore")),
            "The backup failed (Lost the connection to ESXi host 198.51.100.52); cleaning up before the session ends",
        )
        self.assertEqual(
            vcenter_backup._cleanup_message(RuntimeError("")),
            "The backup failed; cleaning up before the session ends",
        )

    def test_the_movers_own_connection_error_names_the_host(self) -> None:
        message = vcenter_backup._disk_failure_message(
            {"id": "repo-1", "name": "local", "type": "local", "path": "/srv/backups"},
            "Disk '[ds] vm/vm.vmdk' opened using transport mode 'nbdssl'\n"
            "Error: failed to read disk data: The server refused connection",
            needed_bytes=None,
            needed_is_disk_size=True,
            free_before=None,
            data_host="198.51.100.52",
        )

        self.assertEqual(
            message, "Lost the connection to ESXi host 198.51.100.52 (failed to read disk data: The server refused connection)"
        )

    def test_other_errors_are_not_taken_for_a_lost_connection(self) -> None:
        error = "Error: VixDiskLib_Open failed: The file is locked"

        message = vcenter_backup._disk_failure_message(
            None, error, needed_bytes=None, needed_is_disk_size=True, free_before=None, data_host="esx"
        )

        self.assertEqual(message, error)


if __name__ == "__main__":
    unittest.main()
