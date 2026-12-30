# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from python.srv.core import subprocess_util
from python.srv.core.subprocess_util import DataPathStalled, run_capped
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


class VCenterDataPathTests(unittest.TestCase):
    def _run(self, side_effect):
        events: list[dict] = []
        with patch.object(vcenter_backup, "run_capped", side_effect=side_effect) as run, patch.object(
            vcenter_backup, "env_int", return_value=180
        ):
            try:
                result = vcenter_backup._run_watched_disk_tool(
                    ["abr-vmdk-tool", "backup"],
                    data_host="198.51.100.52",
                    disk_label="disk 1/5",
                    datastore_path="[ds] vm/vm.vmdk",
                    progress_callback=events.append,
                    check=False,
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
