# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from python.srv.plugins.pve.collection import CollectionError, read_collection
from python.tests.srv.pve import fake_collect
from python.tests.srv.pve.fake_collect import stream

NODE = "pve-a"
FILES = {
    "nodes/pve-a/files/etc/hosts": b"127.0.0.1 localhost\n",
    "nodes/pve-a/files/etc/fstab": b"/dev/sda1 / ext4 defaults 0 1\n",
    "nodes/pve-a/files/root/.ssh/authorized_keys": ("link", "/etc/pve/priv/authorized_keys"),
    "nodes/pve-a/report.json": b"{}",
}


class CollectionTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "answer.tar"

    def read(self, data: bytes, part: str = "node", node: str = NODE):
        self.path.write_bytes(data)
        return read_collection(self.path, part=part, node=node)

    def refused(self, data: bytes, message: str, part: str = "node", node: str = NODE):
        with self.assertRaisesRegex(CollectionError, message):
            self.read(data, part, node)


class AcceptedTest(CollectionTestCase):
    def test_a_node_part_is_read_with_its_items_and_attributes(self):
        how = {"nodes/pve-a/files/etc/hosts": "restore", "nodes/pve-a/files/etc/fstab": "reference"}
        collected = self.read(stream("node", NODE, FILES, how=how, warnings=("a file was skipped",)))
        self.assertEqual([item.path for item in collected.items], list(FILES))
        by_path = {item.path: item for item in collected.items}
        self.assertEqual(by_path["nodes/pve-a/files/etc/fstab"].how, "reference")
        self.assertEqual(by_path["nodes/pve-a/files/root/.ssh/authorized_keys"].link, "/etc/pve/priv/authorized_keys")
        self.assertEqual(
            (by_path["nodes/pve-a/files/etc/hosts"].mode, by_path["nodes/pve-a/files/etc/hosts"].gid), (0o640, 33)
        )
        self.assertEqual(collected.warnings, ["a file was skipped"])
        self.assertTrue(collected.complete)
        self.assertEqual(collected.helper_version, "1.0.18")

    def test_systemd_units_named_with_escapes_are_taken(self):
        files = {
            "nodes/pve-a/files/etc/systemd/system/mnt-pve-pve\\x2d01\\x2dqcow.mount": b"[Mount]\n",
            "nodes/pve-a/files/etc/systemd/system/zfs-import.target.wants/zfs-import@pve\\x2d02\\x2dzfs.service": (
                "link",
                "/usr/lib/systemd/system/zfs-import@.service",
            ),
            "nodes/pve-a/report.json": b"{}",
        }
        collected = self.read(stream("node", NODE, files))

        self.assertEqual([item.path for item in collected.items], list(files))

    def test_the_members_come_back_in_the_streams_order_with_their_content(self):
        collected = self.read(stream("node", NODE, FILES))
        seen = {item.path: (content.read() if content else None) for item, content in collected.members()}
        self.assertEqual(seen["nodes/pve-a/files/etc/hosts"], b"127.0.0.1 localhost\n")
        self.assertIsNone(seen["nodes/pve-a/files/root/.ssh/authorized_keys"])

    def test_a_cluster_part_says_whether_it_is_quorate_and_what_became_of_the_database(self):
        members = {"cluster/raw/config.db": b"db", "cluster/raw/config.db-wal": b"wal", "cluster/pve/storage.cfg": b"x"}
        collected = self.read(stream("cluster", NODE, members, quorate=True), part="cluster")
        self.assertEqual((collected.quorate, collected.database["state"]), (True, "stable"))
        unknown = self.read(stream("cluster", NODE, members, quorate=None), part="cluster")
        self.assertIsNone(unknown.quorate)

    def test_a_part_the_helper_cut_short_is_read_and_says_so(self):
        collected = self.read(stream("node", NODE, FILES, complete=False))
        self.assertFalse(collected.complete)

    def test_what_the_helper_skipped_is_kept(self):
        skipped = ({"path": "/etc/big", "reason": "too-large"},)
        self.assertEqual(self.read(stream("node", NODE, FILES, skipped=skipped)).skipped, list(skipped))


class RefusedTest(CollectionTestCase):
    def test_a_stream_without_a_manifest_is_a_stream_that_stopped_early(self):
        self.refused(stream("node", NODE, FILES, manifest=False), "no manifest")

    def test_something_that_is_not_a_tar_is_refused(self):
        self.refused(b"Can't open perl script\n" * 40, "not a tar stream")

    def test_a_changed_file_is_named(self):
        self.refused(stream("node", NODE, FILES, mismatch="nodes/pve-a/files/etc/hosts"), "etc/hosts differs")

    def test_a_member_the_manifest_does_not_list_is_refused(self):
        self.refused(stream("node", NODE, FILES, extra={"nodes/pve-a/files/etc/extra": b"x"}), "not in the manifest")

    def test_a_member_after_the_manifest_is_refused(self):
        data = stream("node", NODE, FILES)
        out = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(data)) as source, tarfile.open(fileobj=out, mode="w") as target:
            for member in source:
                target.addfile(member, source.extractfile(member) if member.isreg() else None)
            late = tarfile.TarInfo("nodes/pve-a/files/etc/late")
            target.addfile(late, io.BytesIO(b""))
        self.refused(out.getvalue(), "after its manifest")

    def test_a_member_outside_the_part_is_refused_whatever_the_manifest_says(self):
        for name in ("nodes/pve-b/files/etc/hosts", "cluster/pve/storage.cfg", "manifest.jsonx", "etc/passwd"):
            with self.subTest(name=name):
                self.refused(stream("node", NODE, {name: b"x"}), "does not hold")

    def test_a_name_that_leaves_the_backup_is_refused(self):
        for name in ("/etc/passwd", "nodes/pve-a/files/../../x", "nodes/pve-a/files//x", "nodes/pve-a/files/a\\..\\x"):
            with self.subTest(name=name):
                self.refused(stream("node", NODE, {name: b"x"}), "member name|does not hold")

    def test_a_device_is_refused(self):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as tar:
            info = tarfile.TarInfo("nodes/pve-a/files/dev/null")
            info.type, info.devmajor, info.devminor = tarfile.CHRTYPE, 1, 3
            tar.addfile(info)
        self.refused(out.getvalue(), "neither a file nor a symbolic link")

    def test_an_answer_for_another_part_or_another_node_is_refused(self):
        self.refused(stream("cluster", NODE, {"nodes/pve-a/report.json": b"{}"}), "its 'cluster' part, not 'node'")
        self.refused(stream("node", "pve-b", {"nodes/pve-a/report.json": b"{}"}), "named 'pve-b'", node=NODE)

    def test_a_manifest_that_is_not_a_collection_is_refused(self):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as tar:
            body = json.dumps({"format": "something else"}).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        self.refused(out.getvalue(), "not a collection manifest")

    def test_a_database_that_is_called_stable_must_be_in_the_stream(self):
        self.refused(stream("cluster", NODE, {"cluster/pve/a": b"x"}), "no copy of it", part="cluster")

    def test_a_database_that_is_not_stable_must_not_be_in_the_stream(self):
        members = {"cluster/raw/config.db": b"db", "cluster/pve/a": b"x"}
        self.refused(stream("cluster", NODE, members, database_state="unstable"), "did not call stable", part="cluster")

    def test_a_manifest_that_misses_the_database_state_is_refused(self):
        data = stream("cluster", NODE, {"cluster/pve/a": b"x"}, database_state="vanished")
        self.refused(data, "what became of the database", part="cluster")

    def test_a_node_that_calls_a_file_something_odd_is_refused(self):
        self.refused(stream("node", NODE, FILES, how={"nodes/pve-a/files/etc/hosts": "sometimes"}), "mode 'sometimes'")


class StandInTest(unittest.TestCase):
    """The stand-in cluster answers the way the format says, so the provider tests rest on a true picture."""

    def test_every_stand_in_answer_is_accepted(self):
        cluster = fake_collect.StandInCluster()
        self.addCleanup(cluster.cleanup)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.tar"
            for name, node in cluster.nodes.items():
                for part in ("cluster", "node"):
                    path.write_bytes(node.answers[part])
                    read_collection(path, part=part, node=name)


if __name__ == "__main__":
    unittest.main()
