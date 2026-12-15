# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from python.cli import main as cli_main
from python.cli.errors import CommandStopped

ROOT = Path(__file__).resolve().parents[3]


class StoppedCommandTests(unittest.TestCase):
    def _stop(self, raised: BaseException) -> tuple[int, str, list, list]:
        steps: list = []
        err = io.StringIO()
        with patch("python.cli.abr_cli.main", side_effect=raised), patch.object(
            cli_main.os, "kill", side_effect=lambda pid, sig: steps.append(("kill", pid, sig))
        ), patch.object(
            cli_main.signal, "signal", side_effect=lambda sig, handler: steps.append(("signal", sig, handler))
        ), patch.object(
            cli_main.atexit, "_run_exitfuncs", side_effect=lambda: steps.append(("exit handlers",))
        ), redirect_stderr(err):
            code = cli_main.main(["job", "list"])
        return code, err.getvalue(), steps

    def test_ctrl_c_prints_one_line_and_ends_the_process_by_sigint(self) -> None:
        code, err, steps = self._stop(KeyboardInterrupt())

        self.assertEqual(err, "Stopped.\n")
        self.assertEqual(
            steps,
            [
                ("signal", signal.SIGINT, signal.SIG_IGN),
                ("exit handlers",),
                ("signal", signal.SIGINT, signal.SIG_DFL),
                ("kill", os.getpid(), signal.SIGINT),
            ],
        )
        self.assertEqual(code, 130)

    def test_a_command_that_knows_what_its_stop_left_says_that_instead(self) -> None:
        _code, err, _steps = self._stop(CommandStopped("Download stopped; nothing was written."))

        self.assertEqual(err, "Download stopped; nothing was written.\n")

    def test_a_real_ctrl_c_leaves_no_traceback_and_the_usual_exit_status(self) -> None:
        script = (
            "import atexit, sys, time, python.cli.abr_cli as cli\n"
            "atexit.register(lambda: sys.stderr.write('exit handlers ran\\n'))\n"
            "def slow(argv):\n"
            "    print('written before the stop')\n"
            "    sys.stderr.write('ready\\n')\n"
            "    sys.stderr.flush()\n"
            "    time.sleep(30)\n"
            "cli.main = slow\n"
            "from python.cli.main import main\n"
            "raise SystemExit(main(['job', 'list']))\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", script], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        self.assertEqual(process.stderr.readline().strip(), "ready")
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=30)

        self.assertEqual(out, "written before the stop\n")
        self.assertEqual(err, "Stopped.\nexit handlers ran\n")
        self.assertEqual(process.returncode, -signal.SIGINT)


if __name__ == "__main__":
    unittest.main()
