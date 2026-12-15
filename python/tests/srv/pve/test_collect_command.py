# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from python.srv.plugins.pve.collection import read_collection
from python.srv.plugins.pve.node_helper import NodeHelperError, NodeHelperUnsupported
from python.srv.plugins.pve.ssh import NodeShell
from python.tests.srv.pve.fake_collect import stream
from python.tests.srv.pve.fake_ssh import FakeSshNode


class CollectCommandTest(unittest.TestCase):
    """What abr-core asks of the helper's collect-config and what it does with the answer."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.answer = (0, b"", b"")
        self.node = FakeSshNode(self.root, handler=self.handle)
        self.addCleanup(self.node.close)
        self.shell = NodeShell("127.0.0.1", port=self.node.port, password="root-password")
        self.addCleanup(self.shell.close)

    def handle(self, command: str, stdin: bytes):
        return self.answer if "collect-config" in command else None

    def test_the_helper_is_asked_for_a_part_by_name_and_its_stream_is_written_to_the_file(self):
        members = {"nodes/pve-a/files/etc/hosts": b"127.0.0.1 localhost\n", "nodes/pve-a/report.json": b"{}"}
        self.answer = (0, stream("node", "pve-a", members), b"helper note\n")
        out = io.BytesIO()
        messages = self.shell.helper.collect_config("node", out)
        self.assertEqual(messages, "helper note\n")
        self.assertEqual(self.node.commands, ["/usr/bin/perl -T /etc/pve/priv/abr-node-helper collect-config node"])
        path = self.root / "answer.tar"
        path.write_bytes(out.getvalue())
        self.assertEqual(len(read_collection(path, part="node", node="pve-a").items), 2)

    def test_an_older_helper_that_does_not_know_the_command_is_told_apart(self):
        self.answer = (2, b"", b"abr-node-helper: unknown command collect-config\n")
        with self.assertRaises(NodeHelperUnsupported):
            self.shell.helper.collect_config("cluster", io.BytesIO())

    def test_a_helper_that_failed_says_why_in_its_own_words(self):
        self.answer = (1, b"partial", b"abr-node-helper: out of memory\n")
        with self.assertRaisesRegex(NodeHelperError, "could not carry out collect-config: out of memory"):
            self.shell.helper.collect_config("cluster", io.BytesIO())

    def test_a_refusal_is_a_refusal(self):
        self.answer = (2, b"", b"abr-node-helper: invalid command\n")
        with self.assertRaisesRegex(NodeHelperError, "refused collect-config: invalid command"):
            self.shell.helper.collect_config("cluster", io.BytesIO())


if __name__ == "__main__":
    unittest.main()
