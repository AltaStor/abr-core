# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import re
import unittest

from python.srv.plugins.hyperv import vhdx_tool

WRITE_ANCHORS = (b"failed to save data range at offset", b"Error: writing ", b"' failed when it was closed", b"Error: failed to create file '")
READ_ANCHORS = (b"failed to load data range", b"Failed to read from data file!", b"Error: reading ")
OPEN_ANCHORS = (b"Error: failed to initialize '", b"' backup storage at '")
DAMAGE_ANCHORS = (b"CRC32C mismatch for restored chunk ", b"ZSTD decompression error: ", b"ecompressed size mismatch", b"the file ends there")
KEY_ANCHORS = (b"Failed to decrypt backup chunk ",)


class ShippedToolTextTests(unittest.TestCase):
    def setUp(self) -> None:
        path = vhdx_tool.local_tool_path()
        if path is None:
            self.skipTest("no abr-vhdx-tool.exe on this machine")
        self.binary = path.read_bytes()

    def test_the_tool_still_prints_the_failures_the_server_reads_as_a_lost_share(self) -> None:
        missing = [anchor.decode() for anchor in WRITE_ANCHORS + READ_ANCHORS + OPEN_ANCHORS if anchor not in self.binary]

        self.assertEqual(missing, [], "abr-vhdx-tool changed the texts hyperv_backup reads to tell a lost share")

    def test_the_tool_still_prints_what_the_server_reads_as_damaged_data(self) -> None:
        missing = [anchor.decode() for anchor in DAMAGE_ANCHORS + KEY_ANCHORS if anchor not in self.binary]

        self.assertEqual(missing, [], "abr-vhdx-tool changed the texts hyperv_backup reads to tell damaged data and a wrong key")

    def test_each_anchor_is_one_the_server_rules_match(self) -> None:
        from python.srv.plugins.hyperv import hyperv_backup

        samples = {
            b"failed to save data range at offset": "failed to save data range at offset 1",
            b"Error: writing ": "writing 1 bytes to 'x' failed: No such file or directory",
            b"' failed when it was closed": "writing 'x' failed when it was closed: Input/output error",
            b"Error: failed to create file '": "failed to create file 'x': No such file or directory",
            b"failed to load data range": "failed to load data range 1",
            b"Failed to read from data file!": "Failed to read from data file!",
            b"Error: reading ": "reading 1 bytes at 0 of 'x' failed, after 0 bytes: No such file or directory",
        }
        for anchor, sample in samples.items():
            with self.subTest(anchor=anchor):
                rule = hyperv_backup._WRITE_FAILED if anchor in WRITE_ANCHORS else hyperv_backup._READ_FAILED
                self.assertIsNotNone(rule.search(sample))
                self.assertTrue(re.search(re.escape(anchor.decode().strip(" '").replace("Error: ", "")), sample, re.IGNORECASE))


if __name__ == "__main__":
    unittest.main()
