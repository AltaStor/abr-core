# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from python.srv.core import subprocess_util
from python.srv.core.subprocess_util import ProcessCancelled, run_capped


class RunCappedRegressionTests(unittest.TestCase):
    def test_plain_call_returns_stdout_and_returncode(self) -> None:
        result = run_capped(["echo", "hello"], timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "hello")

    def test_check_true_raises_on_nonzero_exit(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError):
            run_capped(["python3", "-c", "import sys; sys.exit(3)"], timeout=5, check=True)

    def test_timeout_kills_process_and_attaches_captured_tail(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            run_capped(["python3", "-u", "-c", "print('partial'); import time; time.sleep(10)"], timeout=0.5)
        self.assertIn("partial", ctx.exception.output)

    def test_output_tail_is_bounded(self) -> None:
        result = run_capped(
            ["python3", "-c", "print('x' * 5000)"],
            timeout=5,
            max_capture_bytes=100,
        )
        self.assertLessEqual(len(result.stdout.encode("utf-8")), 200)  # tail + truncation notice
        self.assertIn("truncated", result.stdout)


class RunCappedTotalsTests(unittest.TestCase):
    LINE = "Data to read: 68157440 bytes in 16 range(s)"

    def run_script(self, script: str, **kwargs) -> list[tuple]:
        seen: list[tuple] = []
        run_capped(
            ["python3", "-u", "-c", script],
            timeout=30,
            nice=False,
            on_progress=lambda percent, block: seen.append(("progress", percent)),
            progress_poll_seconds=0.02,
            **{"on_totals": lambda size, ranges: seen.append(("totals", size, ranges)), **kwargs},
        )
        return seen

    def test_the_totals_come_before_a_percentage_that_arrives_with_them(self) -> None:
        seen = self.run_script(f"import sys; sys.stdout.write('{self.LINE}\\n2%\\n100%\\n{{}}')")

        self.assertEqual(seen, [("totals", 68157440, 16), ("progress", 100)])

    def test_a_line_that_arrives_in_two_halves_is_read_whole_and_once(self) -> None:
        half = len("Data to read: 68157")
        seen = self.run_script(
            "import sys, time\n"
            f"sys.stdout.write('{self.LINE[:half]}'); time.sleep(0.2)\n"
            f"sys.stdout.write('{self.LINE[half:]}\\n'); time.sleep(0.2)\n"
            "sys.stdout.write('7%\\n'); time.sleep(0.2)\n"
        )

        self.assertEqual(seen, [("totals", 68157440, 16), ("progress", 7)])

    def test_a_callback_that_raises_does_not_end_the_run(self) -> None:
        def broken(size: int, ranges: int) -> None:
            raise ValueError("no")

        with self.assertLogs("python.srv.core.subprocess_util", "WARNING"):
            seen = self.run_script(f"print('{self.LINE}'); print('9%')", on_totals=broken)

        self.assertEqual(seen, [("progress", 9)])

    def test_the_line_is_passed_over_when_nobody_asks_for_it(self) -> None:
        self.assertEqual(self.run_script(f"print('{self.LINE}'); print('9%')", on_totals=None), [("progress", 9)])


class RunCappedCancellationTests(unittest.TestCase):
    def test_a_cancelled_run_stops_the_child_while_it_reports_progress(self) -> None:
        script = (
            "import time\n"
            "for pct in range(0, 101, 10):\n"
            "    print(f'{pct}% (1)')\n"
            "    time.sleep(0.3)\n"
        )
        started = time.monotonic()
        with self.assertRaises(ProcessCancelled):
            run_capped(
                ["python3", "-u", "-c", script],
                timeout=30,
                on_progress=lambda pct, idx: None,
                progress_poll_seconds=0.05,
                should_cancel=lambda: True,
            )
        self.assertLess(time.monotonic() - started, 5)

    def test_a_cancelled_run_stops_the_child_with_no_progress_reporter(self) -> None:
        started = time.monotonic()
        with self.assertRaises(ProcessCancelled):
            run_capped(
                ["python3", "-c", "import time; time.sleep(30)"],
                timeout=30,
                progress_poll_seconds=0.05,
                should_cancel=lambda: True,
            )
        self.assertLess(time.monotonic() - started, 5)

    def test_a_progress_callback_that_raises_on_a_stop_cancels_the_run(self) -> None:
        script = (
            "import time\n"
            "for pct in range(0, 101, 10):\n"
            "    print(f'{pct}% (1)')\n"
            "    time.sleep(0.3)\n"
        )

        def raise_on_progress(percent: int, block_index: int) -> None:
            raise RuntimeError("Session stop requested")

        with self.assertRaises(ProcessCancelled):
            run_capped(
                ["python3", "-u", "-c", script],
                timeout=30,
                on_progress=raise_on_progress,
                progress_poll_seconds=0.05,
                should_cancel=lambda: True,
            )

    def test_a_run_nobody_cancelled_finishes_normally(self) -> None:
        result = run_capped(
            ["echo", "hello"],
            timeout=10,
            progress_poll_seconds=0.05,
            should_cancel=lambda: False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "hello")


class RunCappedProgressTests(unittest.TestCase):
    def test_on_progress_receives_percent_and_block_in_order(self) -> None:
        script = (
            "import time\n"
            "for i, pct in enumerate([10, 55, 100], start=1):\n"
            "    print(f'{pct}% ({i})')\n"
            "    time.sleep(0.4)\n"
        )
        updates: list[tuple[int, int]] = []
        result = run_capped(
            ["python3", "-u", "-c", script],
            timeout=10,
            on_progress=lambda pct, idx: updates.append((pct, idx)),
            progress_poll_seconds=0.05,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(updates, [(10, 1), (55, 2), (100, 3)])

    def test_on_progress_deduplicates_repeated_lines(self) -> None:
        script = "import time\nprint('50% (1)')\ntime.sleep(0.4)\nprint('50% (1)')\ntime.sleep(0.4)\nprint('100% (2)')\n"
        updates: list[tuple[int, int]] = []
        run_capped(
            ["python3", "-u", "-c", script],
            timeout=10,
            on_progress=lambda pct, idx: updates.append((pct, idx)),
            progress_poll_seconds=0.05,
        )
        self.assertEqual(updates, [(50, 1), (100, 2)])

    def test_final_stdout_capture_is_unaffected_by_progress_parsing(self) -> None:
        script = "print('20% (1)')\nprint('a marker line')\nprint('100% (2)')\n"
        result = run_capped(
            ["python3", "-c", script],
            timeout=5,
            on_progress=lambda pct, idx: None,
            progress_poll_seconds=0.05,
        )
        self.assertIn("a marker line", result.stdout)
        self.assertIn("100% (2)", result.stdout)

    def test_a_raising_progress_callback_does_not_abort_the_run(self) -> None:
        script = "print('10% (1)')\nprint('100% (2)')\n"

        def boom(_pct, _idx):
            raise RuntimeError("callback bug")

        result = run_capped(
            ["python3", "-u", "-c", script],
            timeout=5,
            on_progress=boom,
            progress_poll_seconds=0.05,
        )
        self.assertEqual(result.returncode, 0)

    def test_timeout_with_progress_callback_still_attaches_captured_tail(self) -> None:
        script = "print('10% (1)'); import time; time.sleep(10)"
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            run_capped(
                ["python3", "-u", "-c", script],
                timeout=0.5,
                on_progress=lambda pct, idx: None,
                progress_poll_seconds=0.05,
            )
        self.assertIn("10% (1)", ctx.exception.output)

    def test_bare_percent_without_block_index_is_reported(self) -> None:
        # The real abr-vmdk-tool prints "42%" with no "(block)" suffix. Requiring
        # the suffix meant its output never matched and the console bar froze at
        # each stage's base value.
        script = (
            "import sys, time\n"
            "for pct in (10, 55, 100):\n"
            "    sys.stdout.write(f'{pct}%\\n')\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.3)\n"
        )
        updates: list[tuple[int, int]] = []
        result = run_capped(
            ["python3", "-u", "-c", script],
            timeout=10,
            on_progress=lambda pct, idx: updates.append((pct, idx)),
            progress_poll_seconds=0.05,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(updates, [(10, 0), (55, 0), (100, 0)])

    def test_carriage_return_separated_updates_arrive_live(self) -> None:
        # The mover separates updates with CR and only emits a newline at the
        # very end ("20%\r41%\r...\n"). Splitting on newline alone held every
        # update back until the process exited, so the bar only moved at stage
        # boundaries. Assert they arrive WHILE the process is still running.
        script = (
            "import sys, time\n"
            "for pct in (20, 41, 62, 83):\n"
            "    sys.stdout.write(f'{pct}%\\r')\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.3)\n"
            "sys.stdout.write('100%\\n')\n"
        )
        updates: list[int] = []
        result = run_capped(
            ["python3", "-u", "-c", script],
            timeout=10,
            on_progress=lambda pct, _idx: updates.append(pct),
            progress_poll_seconds=0.05,
        )
        self.assertEqual(result.returncode, 0)
        # Every step seen, in order — not one lump at the end.
        self.assertEqual(updates, [20, 41, 62, 83, 100])

    def test_partial_percent_token_is_not_reported_early(self) -> None:
        # A chunk ending mid-token ("...\r4" of "42%") must not be read as "4%".
        script = (
            "import sys, time\n"
            "sys.stdout.write('7%\\r4')\n"
            "sys.stdout.flush()\n"
            "time.sleep(0.5)\n"
            "sys.stdout.write('2%\\n')\n"
        )
        updates: list[int] = []
        run_capped(
            ["python3", "-u", "-c", script],
            timeout=10,
            on_progress=lambda pct, _idx: updates.append(pct),
            progress_poll_seconds=0.05,
        )
        self.assertEqual(updates, [7, 42])

    def test_reading_the_progress_leaves_the_offset_the_tool_writes_at(self) -> None:
        with tempfile.TemporaryFile() as handle:
            handle.write(b"6%\n{\n  \"st")
            handle.flush()
            end = os.lseek(handle.fileno(), 0, os.SEEK_CUR)

            self.assertEqual(subprocess_util._read_from(handle, 3), b"{\n  \"st")
            self.assertTrue(subprocess_util._read_tail(handle, 5, True).endswith("  \"st"))
            self.assertEqual(os.lseek(handle.fileno(), 0, os.SEEK_CUR), end)

    def test_a_result_written_in_small_pieces_arrives_whole_while_progress_is_read(self) -> None:
        document = json.dumps({"status": "ok", "merged_from": 2, "names": [f"disk-{index}" for index in range(20)]}, indent=2)
        script = (
            "import os, sys, time\n"
            "for p in (0, 1, 2, 6):\n"
            "    os.write(1, f'{p}%\\n'.encode()); time.sleep(0.001)\n"
            "doc = sys.argv[1]\n"
            "for i in range(0, len(doc), 7):\n"
            "    os.write(1, doc[i:i + 7].encode()); time.sleep(0.0003)\n"
            "os.write(1, b'\\n')\n"
        )
        for _ in range(40):
            result = run_capped(
                ["python3", "-c", script, document],
                timeout=20,
                on_progress=lambda _pct, _idx: None,
                progress_poll_seconds=0.001,
            )
            self.assertEqual(result.stdout, "0%\n1%\n2%\n6%\n" + document + "\n")

    def test_progress_prefix_is_unbuffered_not_line_buffered(self) -> None:
        # -oL flushes on newline only, which never arrives mid-transfer for a
        # CR-separated reporter — the updates would sit in the child's buffer.
        with patch("python.srv.core.subprocess_util.shutil.which", return_value="/usr/bin/stdbuf"):
            self.assertEqual(subprocess_util._progress_prefix(), ["stdbuf", "-o0"])

    def test_progress_prefix_added_to_argv_only_when_on_progress_is_set(self) -> None:
        captured_cmds: list[list[str]] = []

        class _FakeProc:
            args = ["fake"]
            returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        def fake_popen(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            return _FakeProc()

        with patch("python.srv.core.subprocess_util.subprocess.Popen", side_effect=fake_popen):
            run_capped(["true"], timeout=5, nice=False)
            run_capped(["true"], timeout=5, nice=False, on_progress=lambda p, i: None)

        self.assertEqual(captured_cmds[0], ["true"])
        self.assertEqual(captured_cmds[1][-1], "true")
        self.assertIn("stdbuf", captured_cmds[1])

    def test_progress_prefix_degrades_gracefully_when_stdbuf_is_missing(self) -> None:
        subprocess_util._WARNED_NO_STDBUF = False
        with patch("python.srv.core.subprocess_util.shutil.which", return_value=None):
            prefix = subprocess_util._progress_prefix()
        self.assertEqual(prefix, [])


class OldOutputTests(unittest.TestCase):
    """The temp folder is often in memory, so the output of a chatty tool must not pile up there."""

    LINES = "import os, time\nfor n in range(80):\n    os.write(1, b'o' * 50_000); os.write(2, b'e' * 50_000); time.sleep(0.005)\n"
    SCRIPT = LINES + "os.write(1, b'the result'); os.write(2, b'the last error')\n"

    def _run(self, **options) -> tuple[subprocess_util.CompletedProcess, int]:
        """The result, and the largest space one of the two files took at the end."""
        taken: list[int] = []
        read_tail = subprocess_util._read_tail

        def note_space(handle, *args):
            taken.append(os.fstat(handle.fileno()).st_blocks * 512)
            return read_tail(handle, *args)

        with patch.object(subprocess_util, "_read_tail", side_effect=note_space):
            result = run_capped(["python3", "-c", self.SCRIPT], timeout=30, max_capture_bytes=100_000, progress_poll_seconds=0.02, **options)
        return result, max(taken)

    def test_old_output_takes_no_space_and_the_end_is_kept(self) -> None:
        for label, options in {"plain": {}, "with progress": {"on_progress": lambda _percent, _block: None}}.items():
            with self.subTest(label):
                result, taken = self._run(**options)

                self.assertLess(taken, 1_500_000, "4 MB were written to each file")
                self.assertTrue(result.stdout.endswith("ooo" + "the result"))
                self.assertTrue(result.stderr.endswith("eee" + "the last error"))
                self.assertIn("showing last 100000 of 4000010 bytes", result.stdout)
                self.assertNotIn("\0", result.stdout + result.stderr)

    def test_a_file_system_that_cannot_free_it_changes_nothing_else(self) -> None:
        with patch.object(subprocess_util, "_free_file_space", return_value=False):
            result, taken = self._run()

        self.assertGreater(taken, 3_900_000)
        self.assertTrue(result.stdout.endswith("the result"))


if __name__ == "__main__":
    unittest.main()
