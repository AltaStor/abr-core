# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from python.srv.plugins.pve import config_provider
from python.srv.plugins.pve.config_provider import PveConfigProvider
from python.srv.plugins.pve.node_helper import NodeHelperUnsupported
from python.srv.plugins.pve.ssh import SshUnreachableError
from python.srv.services.inventory_backup import provider as providers
from python.srv.services.inventory_backup import sealing
from python.srv.services.inventory_backup.archive import ArchiveWriter, SealedArchive
from python.srv.services.inventory_backup.provider import CollectionFailed
from python.tests.srv.pve.fake_collect import StandInCluster, stream


class ProviderTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.cluster = StandInCluster()
        self.addCleanup(self.cluster.cleanup)
        self.key = sealing.new_data_key()
        self.path = self.root / "backup.sealed"
        patcher = mock.patch.object(config_provider, "ensure_helper", return_value={})
        self.ensure = patcher.start()
        self.addCleanup(patcher.stop)
        mock.patch.object(config_provider, "package_path", return_value=None).start()
        self.addCleanup(mock.patch.stopall)
        self.events: list[dict] = []

    def run_collect(self, cluster: StandInCluster | None = None):
        """Collect into an archive; answers the collection and the verified manifest."""
        cluster = cluster or self.cluster
        provider = PveConfigProvider(connect=lambda record: cluster)
        with self.path.open("wb") as out:
            writer = ArchiveWriter(out, self.key)
            collection = provider.collect({"id": "inv-1"}, writer, self.root / "work", self.events.append)
            manifest = writer.finish({"platform": "proxmox-ve", "warnings": collection.warnings})
        return collection, manifest

    def archive(self) -> SealedArchive:
        return SealedArchive(self.path, self.key)


class CollectingTest(ProviderTestCase):
    def test_a_healthy_cluster_gives_the_layout_of_the_plan(self):
        collection, manifest = self.run_collect()
        paths = {item.path for item in manifest.items}
        self.assertIn("cluster/config.db", paths)
        self.assertIn("cluster/pve/storage.cfg", paths)
        self.assertIn("cluster/pve/priv/authorized_keys", paths)
        self.assertIn("cluster/pve/local", paths)
        self.assertIn("cluster/corosync/authkey", paths)
        self.assertIn("cluster/corosync/corosync.conf", paths)
        for node in ("pve-a", "pve-b"):
            for name in ("files/etc/hosts", "files/etc/network/interfaces", "report.json", "report.txt"):
                self.assertIn(f"nodes/{node}/{name}", paths)
        self.assertNotIn("cluster/raw/config.db", paths)
        self.assertNotIn("cluster/raw/config.db-wal", paths)
        self.archive().verify()
        self.assertFalse(collection.partial)
        self.assertEqual(collection.warnings, [])

    def test_the_collection_says_what_the_envelope_needs(self):
        collection, _ = self.run_collect()
        self.assertEqual(collection.cluster_name, "abrc0")
        self.assertEqual(collection.node_names, ["pve-a", "pve-b"])
        self.assertEqual(collection.platform_version, "9.2.2")
        self.assertEqual(collection.parts, ["cluster", "nodes/pve-a", "nodes/pve-b"])
        self.assertEqual(collection.counts["nodes"], 2)
        self.assertEqual(collection.counts["guests"], 2)
        self.assertGreater(collection.counts["files"], 10)
        self.assertEqual(collection.counts["links"], 3)

    def test_the_database_copy_is_one_file_that_holds_the_files_of_the_tree(self):
        _, manifest = self.run_collect()
        copy = self.root / "config.db"
        copy.write_bytes(self.archive().read_file("cluster/config.db", manifest=manifest))
        with closing(sqlite3.connect(copy)) as database:
            names = {row[0] for row in database.execute("SELECT name FROM tree WHERE type = 8")}
            self.assertEqual(database.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertTrue({"storage.cfg", "user.cfg", "authorized_keys"} <= names)

    def test_the_report_is_also_kept_as_text(self):
        _, manifest = self.run_collect()
        text = self.archive().read_file("nodes/pve-a/report.txt", manifest=manifest).decode()
        self.assertIn("$ pveversion -v", text)
        self.assertIn("pve-manager: 9.2.2", text)
        self.assertIn("(not-installed)", text)
        self.assertIn("no pools available", text)
        self.assertIn("root 0 0 /root /bin/bash", text)

    def test_the_attributes_of_the_nodes_files_are_kept(self):
        _, manifest = self.run_collect()
        item = manifest.by_path["nodes/pve-a/files/etc/network/interfaces"]
        self.assertEqual((item.how, item.mode, item.gid), ("reference", 0o640, 33))
        self.assertEqual(
            manifest.by_path["nodes/pve-a/files/root/.ssh/authorized_keys"].link, "/etc/pve/priv/authorized_keys"
        )

    def test_the_manifest_details_tell_where_the_cluster_part_came_from(self):
        collection, _ = self.run_collect()
        cluster = collection.details["cluster"]
        self.assertEqual((cluster["name"], cluster["taken_from"], cluster["quorate"]), ("abrc0", "pve-a", True))
        self.assertEqual((cluster["database"]["state"], cluster["database"]["copy"]), ("stable", True))
        self.assertEqual(
            [(o["node"], o["part"], o["status"]) for o in collection.details["outcomes"]],
            [("pve-a", "cluster", "ok"), ("pve-a", "node", "ok"), ("pve-b", "node", "ok")],
        )

    def test_the_cluster_part_is_asked_of_one_node_and_the_node_part_of_each(self):
        self.run_collect()
        self.assertEqual(self.cluster.nodes["pve-a"].asked, ["cluster", "node"])
        self.assertEqual(self.cluster.nodes["pve-b"].asked, ["node"])

    def test_the_helper_is_brought_up_to_date_once_on_each_node(self):
        self.run_collect()
        self.assertEqual(self.ensure.call_count, 2)

    def test_the_progress_names_each_node_and_part(self):
        self.run_collect()
        asked = [(event["node"], event["part"]) for event in self.events if event["stage"] == "collect"]
        self.assertEqual(asked, [("pve-a", "cluster"), ("pve-a", "node"), ("pve-b", "node")])
        self.assertEqual(self.events[-1]["stage"], "archive")

    def test_the_connection_is_closed_when_the_run_ends(self):
        self.run_collect()
        self.assertTrue(self.cluster.disconnected)


class QuorumTest(ProviderTestCase):
    def test_the_cluster_part_comes_from_a_quorate_node(self):
        self.cluster.nodes["pve-a"].answers["cluster"] = self.cluster.cluster_stream("pve-a", quorate=False)
        collection, _ = self.run_collect()
        self.assertEqual(collection.details["cluster"]["taken_from"], "pve-b")
        self.assertEqual(self.cluster.nodes["pve-a"].asked[0], "cluster")
        self.assertEqual(collection.warnings, [])

    def test_when_no_node_is_quorate_the_first_answer_is_used_and_the_backup_says_so(self):
        for name, node in self.cluster.nodes.items():
            node.answers["cluster"] = self.cluster.cluster_stream(name, quorate=False)
        collection, _ = self.run_collect()
        self.assertEqual(collection.details["cluster"]["taken_from"], "pve-a")
        self.assertTrue(any("No node reported a quorum" in line for line in collection.warnings))
        self.assertIn(
            ("pve-a", "cluster", "ok", "not quorate"),
            [(o["node"], o["part"], o["status"], o.get("reason")) for o in collection.details["outcomes"]],
        )

    def test_a_node_in_no_cluster_is_taken_as_it_is(self):
        single = StandInCluster(name=None, nodes=("pve-solo",))
        self.addCleanup(single.cleanup)
        single.nodes["pve-solo"].answers["cluster"] = single.cluster_stream("pve-solo", quorate=None)
        collection, _ = self.run_collect(single)
        self.assertEqual(collection.details["cluster"]["taken_from"], "pve-solo")
        self.assertEqual(collection.warnings, [])

    def test_a_node_that_cannot_say_whether_it_is_quorate_counts_as_not(self):
        self.cluster.nodes["pve-a"].answers["cluster"] = self.cluster.cluster_stream("pve-a", quorate=None)
        collection, _ = self.run_collect()
        self.assertEqual(collection.details["cluster"]["taken_from"], "pve-b")


class FailureTest(ProviderTestCase):
    def test_a_node_that_is_offline_is_left_out_and_the_backup_is_partial(self):
        self.cluster.nodes["pve-b"].online = False
        collection, manifest = self.run_collect()
        self.assertTrue(collection.partial)
        self.assertEqual(collection.node_names, ["pve-a", "pve-b"])
        self.assertEqual(collection.parts, ["cluster", "nodes/pve-a"])
        self.assertIn("Node pve-b is offline", collection.warnings[0])
        self.assertFalse(any(item.path.startswith("nodes/pve-b/") for item in manifest.items))
        self.assertEqual(self.cluster.nodes["pve-b"].asked, [])

    def test_a_node_that_does_not_answer_its_part_makes_the_backup_partial(self):
        self.cluster.nodes["pve-b"].answers["node"] = SshUnreachableError("The SSH connection to pve-b broke")
        collection, manifest = self.run_collect()
        self.assertTrue(collection.partial)
        self.assertFalse(any(item.path.startswith("nodes/pve-b/") for item in manifest.items))
        self.assertIn("Node pve-b gave no usable part", collection.warnings[0])
        failed = [o for o in collection.details["outcomes"] if o["status"] == "failed"]
        self.assertEqual([(o["node"], o["part"]) for o in failed], [("pve-b", "node")])

    def test_a_helper_too_old_for_the_command_is_told_apart_in_the_warning(self):
        self.cluster.nodes["pve-b"].answers["node"] = NodeHelperUnsupported("The node helper on pve-b is too old")
        collection, _ = self.run_collect()
        self.assertTrue(collection.partial)
        self.assertIn("too old", collection.warnings[0])

    def test_a_stream_that_does_not_match_its_manifest_is_not_taken(self):
        bad = self.cluster.node_stream("pve-b", mismatch="nodes/pve-b/files/etc/hosts")
        self.cluster.nodes["pve-b"].answers["node"] = bad
        collection, manifest = self.run_collect()
        self.assertTrue(collection.partial)
        self.assertFalse(any(item.path.startswith("nodes/pve-b/") for item in manifest.items))
        self.assertIn("does not match its manifest", collection.warnings[0])

    def test_the_next_node_gives_the_cluster_part_when_the_first_fails(self):
        self.cluster.nodes["pve-a"].answers["cluster"] = SshUnreachableError("broke")
        collection, _ = self.run_collect()
        self.assertEqual(collection.details["cluster"]["taken_from"], "pve-b")
        statuses = [(o["node"], o["part"], o["status"]) for o in collection.details["outcomes"]]
        self.assertIn(("pve-a", "cluster", "failed"), statuses)

    def test_without_the_cluster_part_there_is_no_backup(self):
        for node in self.cluster.nodes.values():
            node.answers["cluster"] = SshUnreachableError("broke")
        with self.assertRaisesRegex(CollectionFailed, "No node gave the cluster part: pve-a: broke; pve-b: broke"):
            self.run_collect()
        self.assertTrue(self.cluster.disconnected)

    def test_a_cluster_with_no_node_online_has_nothing_to_collect_from(self):
        for node in self.cluster.nodes.values():
            node.online = False
        with self.assertRaisesRegex(CollectionFailed, "No node of the cluster is online"):
            self.run_collect()

    def test_a_node_name_that_cannot_be_kept_in_a_backup_is_refused(self):
        self.cluster.nodes["../evil"] = self.cluster.nodes.pop("pve-b")
        self.cluster.nodes["../evil"].name = "../evil"
        with self.assertRaisesRegex(CollectionFailed, "cannot be kept in a backup"):
            self.run_collect()

    def test_a_part_cut_short_at_the_limit_makes_the_backup_partial(self):
        self.cluster.nodes["pve-b"].answers["node"] = self.cluster.node_stream("pve-b", complete=False)
        collection, _ = self.run_collect()
        self.assertTrue(collection.partial)
        self.assertIn("cut short", collection.warnings[0])

    def test_what_the_helper_warns_of_is_kept_with_the_node_that_said_it(self):
        answer = self.cluster.node_stream(
            "pve-b", warnings=("/etc/big was not taken",), skipped=({"path": "/etc/big", "reason": "too-large"},)
        )
        self.cluster.nodes["pve-b"].answers["node"] = answer
        collection, _ = self.run_collect()
        self.assertEqual(collection.warnings, ["pve-b: /etc/big was not taken"])
        self.assertEqual(collection.details["skipped"], [{"path": "/etc/big", "reason": "too-large", "node": "pve-b"}])
        self.assertFalse(collection.partial)

    def test_nodes_with_different_versions_are_noted(self):
        self.cluster.nodes["pve-b"].answers["node"] = self.cluster.node_stream("pve-b", "9.3.1")
        collection, _ = self.run_collect()
        self.assertIn("different versions: 9.2.2, 9.3.1", collection.warnings[0])
        self.assertEqual(collection.platform_version, "9.2.2")


class DatabaseCopyTest(ProviderTestCase):
    def test_a_database_the_node_could_not_read_twice_leaves_the_file_tree_alone_in_the_backup(self):
        members = self.cluster.cluster_members()
        del members["cluster/raw/config.db"], members["cluster/raw/config.db-wal"]
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members, database_state="unstable")
        collection, manifest = self.run_collect()
        self.assertNotIn("cluster/config.db", manifest.by_path)
        self.assertIn("cluster/pve/storage.cfg", manifest.by_path)
        self.assertIn("could not be copied (unstable)", collection.warnings[0])
        self.assertFalse(collection.details["cluster"]["database"]["copy"])
        self.assertFalse(collection.partial)

    def test_a_damaged_database_is_left_out_with_the_reason(self):
        members = self.cluster.cluster_members()
        members["cluster/raw/config.db"] = b"this is not a database" * 50
        members["cluster/raw/config.db-wal"] = b""
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members)
        collection, manifest = self.run_collect()
        self.assertNotIn("cluster/config.db", manifest.by_path)
        self.assertIn("could not be recovered", collection.warnings[0])

    def test_files_that_changed_after_the_database_was_read_are_reported_once(self):
        members = self.cluster.cluster_members()
        members["cluster/pve/storage.cfg"] = b"dir: local\n\tpath /changed\n"
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members)
        collection, _ = self.run_collect()
        self.assertEqual(len(collection.warnings), 1)
        self.assertIn("storage.cfg", collection.warnings[0])

    def test_the_warning_counts_the_files_of_the_tree_and_not_its_links(self):
        members = self.cluster.cluster_members()
        members["cluster/pve/storage.cfg"] = b"dir: local\n\tpath /changed\n"
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members)
        collection, _ = self.run_collect()
        files = len(self.cluster.pve_files)
        self.assertIn(f"1 of the {files} files differ", collection.warnings[0])

    def test_the_status_every_node_rewrites_all_the_time_is_no_reason_to_warn(self):
        self.cluster.pve_files["nodes/pve-a/lrm_status"] = b'{"timestamp":1}'
        members = self.cluster.cluster_members()
        members["cluster/pve/nodes/pve-a/lrm_status"] = b'{"timestamp":11}'
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members)
        collection, _ = self.run_collect()
        self.assertEqual(collection.warnings, [])


class CheckingTest(ProviderTestCase):
    def check(self) -> list[str]:
        manifest = self.archive().verify()
        return PveConfigProvider().check(self.archive(), manifest, self.root / "check")

    def test_a_sound_backup_has_nothing_to_report(self):
        self.run_collect()
        self.assertEqual(self.check(), [])

    def test_a_backup_without_the_database_copy_says_so(self):
        members = self.cluster.cluster_members()
        del members["cluster/raw/config.db"], members["cluster/raw/config.db-wal"]
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members, database_state="unstable")
        self.run_collect()
        self.assertIn("no database copy", self.check()[0])

    def test_the_status_every_node_rewrites_all_the_time_does_not_fail_a_check(self):
        self.cluster.pve_files["nodes/pve-a/lrm_status"] = b'{"timestamp":1}'
        members = self.cluster.cluster_members()
        members["cluster/pve/nodes/pve-a/lrm_status"] = b'{"timestamp":11}'
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members)
        self.run_collect()
        self.assertEqual(self.check(), [])

    def test_a_database_that_disagrees_with_the_tree_is_reported(self):
        members = self.cluster.cluster_members()
        members["cluster/pve/user.cfg"] = b"user:someone@pam:1:0::::::\n"
        self.cluster.nodes["pve-a"].answers["cluster"] = stream("cluster", "pve-a", members)
        self.run_collect()
        problems = self.check()
        self.assertEqual(len(problems), 1)
        self.assertIn("user.cfg", problems[0])


class RegistryTest(unittest.TestCase):
    def test_the_platform_id_finds_the_provider(self):
        self.assertIsInstance(providers.provider_for("proxmox-ve"), PveConfigProvider)

    def test_a_platform_without_inventory_backups_is_refused_by_name(self):
        with self.assertRaisesRegex(providers.NoProvider, "not available for vsphere"):
            providers.provider_for("vsphere")


class ReportTextTest(unittest.TestCase):
    def test_a_report_without_commands_is_an_empty_line(self):
        self.assertEqual(config_provider.report_text({}), "\n")

    def test_the_version_is_the_managers_not_the_kernels(self):
        self.assertIsNone(config_provider.product_version({}))
        document = {
            "commands": [{"argv": ["pveversion", "-v"], "stdout": "proxmox-ve: 9.3.0\npve-manager: 9.3.1 (x)\n"}]
        }
        self.assertEqual(config_provider.product_version(document), "9.3.1")


if __name__ == "__main__":
    unittest.main()
