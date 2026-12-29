# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Restores of a chain on S3 give the tools the threads and read-ahead of the server settings, and leave chains in
# folders and older tools as they were.

from __future__ import annotations

import pathlib
import unittest
from unittest.mock import patch

from python.srv.plugins.hyperv import vhdx_tool
from python.srv.plugins.vcenter import vcenter_restore
from python.tests.srv.s3_keys import S3_KEYS

S3 = {"type": "s3", "s3": {"bucket": "abr", **S3_KEYS, "endpoint_url": "http://minio:9000"}}
LOCAL = {"type": "local", "path": "/srv/abr"}
SETTINGS = {"ALTASTOR_S3_READ_THREADS": "8", "ALTASTOR_S3_READ_AHEAD": "16"}


def vsphere_restore(repository: dict, *, takes_threads: bool) -> list[str]:
    with (
        patch.dict("os.environ", SETTINGS),
        patch.object(vcenter_restore, "disk_tool_reads_with_threads", return_value=takes_threads),
    ):
        return vcenter_restore._build_abr_restore_command(
            tool_path=pathlib.Path("/opt/abr-vmdk-tool"),
            repository=repository,
            abr_path="demo-vm/task-1",
            backup_name="01-demo-vm.vmdk",
            remote_datastore_path="[datastore1] demo-vm-restored/01-demo-vm.vmdk",
            host="vc.local",
            port=443,
            username="administrator",
            password="secret",
            thumbprint="AA:BB",
            vm_moref="vm-101",
            transport_mode="nbdssl",
        )


class VsphereRestoreTests(unittest.TestCase):
    def test_a_chain_on_s3_is_read_with_the_settings(self) -> None:
        command = vsphere_restore(S3, takes_threads=True)
        index = command.index("--read-threads")
        self.assertEqual(command[index:index + 4], ["--read-threads", "8", "--read-ahead", "16"])

    def test_a_chain_in_a_folder_or_an_older_tool_gets_no_read_options(self) -> None:
        self.assertNotIn("--read-threads", vsphere_restore(LOCAL, takes_threads=True))
        self.assertNotIn("--read-threads", vsphere_restore(S3, takes_threads=False))


class HyperVRestoreTests(unittest.TestCase):
    def test_a_chain_on_s3_is_read_with_the_settings_when_the_tool_takes_them(self) -> None:
        with patch.dict("os.environ", SETTINGS), patch.object(vhdx_tool, "_local_tool_mentions", return_value=True):
            self.assertEqual(
                vhdx_tool.chain_read_invocation(S3), ["--read-threads", "8", "--read-ahead", "16"]
            )
            self.assertEqual(vhdx_tool.chain_read_invocation(LOCAL), [])

    def test_an_older_tool_gets_no_read_options(self) -> None:
        with patch.dict("os.environ", SETTINGS), patch.object(vhdx_tool, "_local_tool_mentions", return_value=False):
            self.assertEqual(vhdx_tool.chain_read_invocation(S3), [])
