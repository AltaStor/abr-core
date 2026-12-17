# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import re
import unittest
from pathlib import Path

from python.srv.plugins.hyperv import vhdx_tool

SCRIPTS = Path(vhdx_tool.__file__).resolve().parent / "scripts"
VOLUME_SCRIPTS = ("inventory.ps1", "host_resources.ps1")


class NodeVolumesTests(unittest.TestCase):
    def test_a_node_lists_only_the_volumes_mounted_on_it(self) -> None:
        for name in VOLUME_SCRIPTS:
            with self.subTest(script=name):
                script = (SCRIPTS / name).read_text(encoding="utf-8")

                self.assertNotIn("Get-Volume", script)
                self.assertIn("Get-CimInstance Win32_Volume -Filter 'DriveType=3'", script)

    def test_a_volume_is_named_by_its_letter_with_one_colon(self) -> None:
        for name in VOLUME_SCRIPTS:
            with self.subTest(script=name):
                script = (SCRIPTS / name).read_text(encoding="utf-8")

                self.assertIn('name = "$($_.DriveLetter)"; path = "$($_.DriveLetter)\\"', script)
                self.assertNotRegex(script, re.escape("$($_.DriveLetter):"))

    def test_free_space_and_capacity_come_from_the_same_volume(self) -> None:
        for name in VOLUME_SCRIPTS:
            with self.subTest(script=name):
                script = (SCRIPTS / name).read_text(encoding="utf-8")

                self.assertRegex(script, r"capacity = (\[int64\])?\$_\.Capacity; free = (\[int64\])?\$_\.FreeSpace")

    def test_the_scripts_stay_ascii_for_windows_powershell_5(self) -> None:
        for name in VOLUME_SCRIPTS:
            with self.subTest(script=name):
                (SCRIPTS / name).read_bytes().decode("ascii")


if __name__ == "__main__":
    unittest.main()
