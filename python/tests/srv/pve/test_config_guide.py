# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The restore guides of a Proxmox VE inventory backup, and what they read from the report and the cluster's files.

Each guide is checked by its steps; the wording of a step is checked where a rule depends on it.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from python.srv.plugins.pve import config_guide
from python.srv.plugins.pve.config_report import Report, pam_users, parse_corosync, parse_storage_cfg
from python.srv.services.inventory_backup.archive import Item
from python.srv.services.inventory_backup.guide import GuideError, Step, command, pipeline, render_text
from python.tests.srv.pve import guide_fixture as fixture

NODE_STEPS = [
    "Check the backup",
    "Download the node's files",
    "Remove the lost node from the cluster",
    "Install Proxmox VE",
    "Copy the node's files back",
    "Check the network settings",
    "Disks, pools and volume groups",
    "Local accounts",
    "Packages and version",
    "Reboot and check",
    "Join the cluster",
    "ABR",
    "Remove the downloaded files",
]
# The steps of a lost node with an HA guest whose disks were on the node's own storage
HA_NODE_STEPS = NODE_STEPS[:-2] + [
    "Guests HA moved",
    "ABR",
    "Give the HA guests back to HA",
    "Remove the downloaded files",
]
CLUSTER_STEPS = [
    "Check the backup",
    "Keep the old nodes off",
    "Download the backup",
    "Install the nodes",
    "Copy the node's files back",
    "Check the network settings",
    "Disks, pools and volume groups",
    "Local accounts",
    "Packages and version",
    "Put the cluster database back",
    "Check the cluster",
    "ABR",
    "Remove the downloaded files",
]


class GuideStepsTest(unittest.TestCase):
    """T13: the steps of each guide for a two-node cluster with a QDevice and for a single node."""

    def check(self, stored: fixture.StoredGuideBackup, failure: str, titles: list[str], **options: str) -> str:
        guide = fixture.guide(stored, failure, **options)
        self.assertEqual([step.title for step in guide.steps], titles)
        text = render_text(guide)
        for number, title in enumerate(titles, start=1):
            self.assertIn(f"{number}. {title}", text)
        return text

    def test_a_lost_node_on_zfs_with_a_data_pool(self) -> None:
        self.check(fixture.two_nodes(), "node", NODE_STEPS, node="pve-b")

    def test_a_lost_node_on_lvm_with_a_data_volume_group_and_a_mounted_disk(self) -> None:
        self.check(fixture.two_nodes(), "node", HA_NODE_STEPS, node="pve-a")

    def test_a_lost_cluster(self) -> None:
        self.check(fixture.two_nodes(), "cluster", CLUSTER_STEPS)

    def test_how_to_find_a_file(self) -> None:
        titles = ["Find the backup before the mistake", "See what changed", "Ask for the guide of the file"]
        self.check(fixture.two_nodes(), "file", titles)

    def test_a_storage_setting(self) -> None:
        titles = ["Download it", "Compare it with the file now", "Put it back through Proxmox", "Remove the download"]
        self.check(fixture.two_nodes(), "file", titles, path="cluster/pve/storage.cfg")

    def test_a_guest_configuration(self) -> None:
        titles = ["Download it", "Compare it with the file now", "Put it back", "Remove the download"]
        self.check(fixture.two_nodes(), "file", titles, path="cluster/pve/nodes/pve-a/qemu-server/100.conf")

    def test_a_file_of_a_node(self) -> None:
        titles = ["Download it", "Compare it with the file now", "Put it back", "Remove the download"]
        self.check(fixture.two_nodes(), "file", titles, path="nodes/pve-b/files/etc/hosts")

    def test_a_damaged_database_with_a_healthy_node(self) -> None:
        titles = [
            "Check that the other nodes are well",
            "Choose the database copy",
            "Download the database copy",
            "Put the copy in place",
            "Check",
            "Remove the download",
        ]
        self.check(fixture.two_nodes(), "database", titles, node="pve-b")

    def test_a_single_node_lost(self) -> None:
        titles = [
            "Check the backup",
            "Download the backup",
            "Install Proxmox VE",
            "Copy the node's files back",
            "Check the network settings",
            "Packages and version",
            "Put the cluster database back",
            "Check the node",
            "ABR",
            "Remove the downloaded files",
        ]
        self.check(fixture.solo(), "cluster", titles)

    def test_a_single_node_with_a_damaged_database(self) -> None:
        titles = [
            "Check the backup",
            "Download the database copy",
            "Put the copy in place",
            "Check",
            "Remove the download",
        ]
        self.check(fixture.solo(), "database", titles)


class NodeGuideTest(unittest.TestCase):
    def test_the_qdevice_stays_and_the_node_joins_on_both_links(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "node", node="pve-a")
        commands = [line for step in guide.steps for line in step.commands]

        self.assertIn("pvecm delnode pve-a", commands)
        self.assertNotIn("pvecm qdevice remove", "\n".join(commands))
        self.assertIn("pvecm add 192.0.2.12 --link0 192.0.2.11 --link1 198.51.100.11", commands)
        self.assertIn("systemctl enable --now corosync-qdevice", commands)

    def test_only_the_files_a_restore_copies_and_the_enable_links_are_put_back(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "node", node="pve-b")
        copy = "\n".join(next(step for step in guide.steps if step.title == "Copy the node's files back").commands)

        self.assertIn("nodes/pve-b/files/etc/hostname", copy)
        self.assertIn("nodes/pve-b/files/etc/systemd/system/multi-user.target.wants", copy)
        self.assertIn("--exclude=nodes/pve-b/files/root/.ssh/authorized_keys", copy)
        self.assertNotIn("etc/zfs/zpool.cache", copy)
        self.assertNotIn("etc/network/interfaces", copy)
        self.assertNotIn("ceph.service", copy)
        self.assertNotIn("cron.d/vzdump", copy)

    def test_a_link_left_out_by_name_is_matched_as_it_is_written(self) -> None:
        node = config_guide.NodeView("pve-a", None, [], None, [])
        wants = "etc/systemd/system/multi-user.target.wants/"
        node.files = {
            path: Item(path, kind, link="/dev/null" if kind == "link" else "")
            for path, kind in (
                (wants + "a.service", "file"),
                (wants + "b.service", "file"),
                (wants + "d.service", "file"),
                (wants + "mnt-pve-pve\\x2d01.mount", "link"),
                (wants + "c[1]*?.service", "link"),
            )
        }
        words = config_guide._extract_words("/root/a.tar.gz", node, {wants + name for name in ("a.service", "b.service", "d.service")})

        self.assertEqual(words[-1], "nodes/pve-a/files/etc/systemd")
        self.assertEqual(
            sorted(word for word in words if word.startswith("--exclude=")),
            [
                "--exclude=nodes/pve-a/files/" + wants + "c\\[1]\\*\\?.service",
                "--exclude=nodes/pve-a/files/" + wants + "mnt-pve-pve\\\\x2d01.mount",
            ],
        )

    def test_the_old_host_id_is_not_put_back_on_a_zfs_root_but_is_on_another_root(self) -> None:
        def copy(node: str) -> str:
            guide = fixture.guide(fixture.two_nodes(), "node", node=node)
            return "\n".join(next(step for step in guide.steps if step.title == "Copy the node's files back").commands)

        self.assertNotIn("etc/hostid", copy("pve-b"))
        self.assertIn("nodes/pve-a/files/etc/hostid", copy("pve-a"))

    def test_the_copy_step_tells_why_a_zfs_root_gets_no_host_id_back(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "node", node="pve-b")
        step = next(step for step in guide.steps if step.title == "Copy the node's files back")
        text = " ".join(step.text)
        self.assertIn("pve-b has a ZFS root file system and does not get its old /etc/hostid back", text)
        self.assertIn("imported with -f", text)

    def test_a_data_pool_is_imported_with_force_only_where_the_root_is_zfs(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "node", node="pve-b")
        commands = next(step for step in guide.steps if step.title == "Disks, pools and volume groups").commands
        self.assertIn("zpool import -f tank", commands)
        self.assertNotIn("zpool import tank", commands)

    def test_the_host_id_file_of_a_zfs_root_is_kept_for_reference_in_the_file_guide(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "file", path="nodes/pve-b/files/etc/hostid")
        facts = {fact.label: fact.value for group in guide.facts for fact in group.facts}
        self.assertEqual(facts["Restore"], "kept for reference")
        guide = fixture.guide(fixture.two_nodes(), "file", path="nodes/pve-a/files/etc/hostid")
        facts = {fact.label: fact.value for group in guide.facts for fact in group.facts}
        self.assertEqual(facts["Restore"], "copied back by a restore")

    def test_a_two_node_cluster_without_a_qdevice_gets_one_expected_vote_first(self) -> None:
        stored = fixture.two_nodes()
        conf = fixture.COROSYNC.split("quorum {")[0] + "quorum {\n  provider: corosync_votequorum\n}\n"
        stored.content["cluster/corosync/corosync.conf"] = conf.encode()
        guide = fixture.guide(stored, "node", node="pve-b")
        remove = next(step for step in guide.steps if step.title == "Remove the lost node from the cluster")

        self.assertEqual(remove.commands, ["pvecm expected 1", "pvecm delnode pve-b"])
        self.assertNotIn("corosync-qdevice", render_text(guide))

    def test_a_node_the_backup_lacks_is_named_in_a_warning(self) -> None:
        prefix = "nodes/pve-b/"
        stored = fixture.two_nodes(
            partial=True, warnings=("Node pve-b is offline: its part and report are not in this backup",)
        )
        stored.without(*[item.path for item in stored.items if item.path.startswith(prefix)])
        guide = fixture.guide(stored, "node", node="pve-b")

        self.assertTrue(any("holds no part of node pve-b" in line for line in guide.warnings))
        self.assertIn("Node pve-b is offline: its part and report are not in this backup", guide.warnings)

    def test_the_node_must_be_named_and_known(self) -> None:
        with self.assertRaisesRegex(GuideError, "Name the node"):
            fixture.guide(fixture.two_nodes(), "node")
        with self.assertRaisesRegex(GuideError, "holds no node pve-z; its nodes are pve-a, pve-b"):
            fixture.guide(fixture.two_nodes(), "node", node="pve-z")

    def test_a_single_node_is_restored_whole(self) -> None:
        guide = fixture.guide(fixture.solo(), "node")

        self.assertEqual(guide.failure, "node")
        self.assertIn("has no cluster", guide.summary[0])
        self.assertTrue(any(step.title == "Put the cluster database back" for step in guide.steps))

    def test_the_data_lists_the_nodes_disks_pools_and_storages(self) -> None:
        data = fixture.guide(fixture.two_nodes(), "node", node="pve-b").data
        node = data["nodes"][0]

        self.assertEqual(data["cluster"]["qdevice"]["host"], "192.0.2.30")
        self.assertEqual([disk["name"] for disk in node["disks"]], ["sda", "sdb", "sdc", "nvme0n1"])
        self.assertEqual(node["pools"][1]["layout"][0], "mirror")
        self.assertEqual([storage["id"] for storage in node["storages"]], ["local", "tank"])
        json.dumps(data)

    def test_a_long_list_of_guests_is_counted_and_left_to_the_backups_file_list(self) -> None:
        stored = fixture.two_nodes()
        for number in range(300, 325):
            stored.file(f"cluster/pve/nodes/pve-b/qemu-server/{number}.conf", f"name: vm{number}\n")
        guide = fixture.guide(stored, "node", node="pve-b")
        facts = [fact.value for group in guide.facts for fact in group.facts if fact.label == "Guests"]
        step = next(step for step in guide.steps if step.title == "ABR")

        self.assertEqual(len(facts), 1)
        self.assertTrue(facts[0].startswith("VM 101 db, VM 300 vm300, "))
        self.assertIn(
            "VM 318 vm318 and 6 more, 26 in all, whose configurations are under cluster/pve/nodes/pve-b", facts[0]
        )
        self.assertNotIn("vm319", facts[0] + " ".join(step.text))
        # The command goes on over two lines
        self.assertEqual(
            " ".join(step.commands[-1].replace("\\\n", " ").split()),
            f"abr inventory-backup files --name {fixture.NAME} --repo Main --path cluster/pve/nodes/pve-b",
        )
        self.assertEqual(len(guide.data["nodes"][0]["guests"]), 26)

    def test_a_short_list_of_guests_is_named_whole(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "node", node="pve-a")
        step = next(step for step in guide.steps if step.title == "ABR")

        self.assertIn("Guests in the backup: VM 100 web (HA), CT 200 dns.", step.text)
        self.assertEqual(len(step.commands), 2)


class HaGuestsTest(unittest.TestCase):
    """What the guide of a lost node says of the guests HA moved to another node when it fenced the node."""

    def steps(self, stored: fixture.StoredGuideBackup, node: str = "pve-a") -> dict[str, Step]:
        return {step.title: step for step in fixture.guide(stored, "node", node=node).steps}

    def with_guest(self, config: str, state: str = "state started") -> fixture.StoredGuideBackup:
        """VM 100, the HA guest of pve-a, with this configuration and HA state."""
        stored = fixture.two_nodes()
        stored.content["cluster/pve/nodes/pve-a/qemu-server/100.conf"] = config.encode()
        stored.content["cluster/pve/ha/resources.cfg"] = f"vm: 100\n\t{state}\n".encode()
        return stored

    def test_a_guest_on_the_lost_storage_is_held_moved_back_and_released(self) -> None:
        steps = self.steps(fixture.two_nodes())

        self.assertEqual(
            steps["Remove the lost node from the cluster"].commands,
            ["ha-manager status", "ha-manager set vm:100 --state disabled", "pvecm delnode pve-a"],
        )
        self.assertEqual(
            [line.replace("\\\n    ", "") for line in steps["Guests HA moved"].commands],
            [
                "ha-manager status",
                "mv /etc/pve/nodes/pve-b/qemu-server/100.conf /etc/pve/nodes/pve-a/qemu-server/",
            ],
        )
        self.assertEqual(steps["Give the HA guests back to HA"].commands, ["ha-manager set vm:100 --state started"])

    def test_the_summary_says_that_ha_guests_are_not_in_the_nodes_folder(self) -> None:
        summary = " ".join(fixture.guide(fixture.two_nodes(), "node", node="pve-a").summary)

        self.assertIn("Its HA guests are the exception, VM 100 web: HA moves them to another node", summary)

    def test_a_container_gets_its_old_state_back_under_its_own_name(self) -> None:
        stored = fixture.two_nodes()
        stored.content["cluster/pve/ha/resources.cfg"] = b"ct: 200\n\tgroup all\n\tstate stopped\n"
        steps = self.steps(stored)

        self.assertIn(
            "mv /etc/pve/nodes/pve-b/lxc/200.conf /etc/pve/nodes/pve-a/lxc/", steps["Guests HA moved"].commands
        )
        self.assertEqual(steps["Give the HA guests back to HA"].commands, ["ha-manager set ct:200 --state stopped"])

    def test_a_guest_that_runs_on_another_node_is_never_stopped(self) -> None:
        shared = "scsi0: iso:vm-100-disk-0,size=8G\n"
        cases = {
            "shared storage": self.with_guest(shared),
            "a local disk it does not use": self.with_guest(shared + "unused0: local-lvm:vm-100-disk-1\n"),
            "a local image in its CD drive": self.with_guest(shared + "ide2: local:iso/debian.iso,media=cdrom\n"),
            "a local disk in a snapshot": self.with_guest(shared + "\n[before]\nscsi0: local-lvm:vm-100-disk-0\n"),
            "a storage that storage.cfg lacks": self.with_guest("scsi0: gone:vm-100-disk-0\n"),
        }
        replicated = fixture.two_nodes()
        replicated.file("cluster/pve/replication.cfg", "local: 100-0\n\ttarget pve-b\n\tschedule */15\n")
        cases["storage replication"] = replicated
        for name, stored in cases.items():
            with self.subTest(name):
                steps = self.steps(stored)
                commands = [line for step in steps.values() for line in step.commands]
                self.assertFalse([line for line in commands if "--state" in line or line.startswith("mv ")])
                self.assertIn("ha-manager migrate vm:100 pve-a", steps["Guests HA moved"].commands)

    def test_a_guest_ha_leaves_alone_is_not_named_as_moved(self) -> None:
        for state in ("disabled", "ignored"):
            with self.subTest(state):
                stored = self.with_guest("scsi0: local-lvm:vm-100-disk-0\n", f"state {state}")
                self.assertEqual([title for title in self.steps(stored)], NODE_STEPS)

    def test_with_more_nodes_the_administrator_names_the_one_ha_chose(self) -> None:
        stored = fixture.two_nodes()
        stored.fields["node_names"] = ["pve-a", "pve-b", "pve-c"]
        moved = self.steps(stored)["Guests HA moved"]

        self.assertIn("/etc/pve/nodes/<node>/qemu-server/100.conf", " ".join(moved.commands))
        self.assertIn("with the node it is on in place of <node>", " ".join(moved.text))


class PackageSourcesTest(unittest.TestCase):
    """The sources of the new installation that the old node did not have go before apt update."""

    def commands(self, stored: fixture.StoredGuideBackup, failure: str = "node", **options: str) -> list[str]:
        guide = fixture.guide(stored, failure, **options)
        step = next(step for step in guide.steps if step.title == "Packages and version")
        return [" ".join(line.replace("\\\n", " ").split()) for line in step.commands]

    def test_all_but_the_old_nodes_sources_are_removed_first(self) -> None:
        commands = self.commands(fixture.two_nodes(), node="pve-b")
        remove = next(line for line in commands if line.startswith("find "))

        self.assertEqual(
            remove,
            "find /etc/apt/sources.list.d -maxdepth 1 -type f \\( -name '*.list' -o -name '*.sources' \\) "
            "! -name debian.sources ! -name pve-enterprise.sources -print -delete",
        )
        self.assertLess(commands.index(remove), commands.index("apt update"))

    def test_each_node_of_a_lost_cluster_keeps_its_own(self) -> None:
        stored = fixture.two_nodes().without("nodes/pve-b/files/etc/apt/sources.list.d/pve-enterprise.sources")
        first, second = [line for line in self.commands(stored, "cluster") if line.startswith("find ")]

        self.assertIn("pve-enterprise.sources", first)
        self.assertNotIn("pve-enterprise.sources", second)

    def test_nothing_is_removed_when_the_backup_lacks_the_nodes_apt_settings(self) -> None:
        stored = fixture.two_nodes()
        stored.without(*[item.path for item in stored.items if "/files/etc/apt/" in item.path])

        self.assertEqual(self.commands(stored, node="pve-b")[0], "apt update")

    def test_the_command_does_what_it_says(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            sources = Path(folder) / "sources.list.d"
            sources.mkdir()
            for name in ("debian.sources", "pve-enterprise.sources", "ceph.sources", "old.list", "README"):
                (sources / name).write_text("x\n")
            remove = next(line for line in self.commands(fixture.two_nodes(), node="pve-b") if line.startswith("find "))
            subprocess.run(
                ["sh", "-c", remove.replace("/etc/apt/sources.list.d", str(sources))], check=True, capture_output=True
            )

            self.assertEqual(
                sorted(path.name for path in sources.iterdir()), ["README", "debian.sources", "pve-enterprise.sources"]
            )


class HostKeyTest(unittest.TestCase):
    """A node installed again changes its SSH host key twice: to a new one, and at the reboot back to its own."""

    REFUSED_AGAIN = "SSH now refuses {} again because the host key changed"

    def text(self, stored: fixture.StoredGuideBackup, failure: str, title: str, **options: str) -> str:
        guide = fixture.guide(stored, failure, **options)
        return " ".join(next(step for step in guide.steps if step.title == title).text)

    def test_the_download_step_announces_both_changes(self) -> None:
        for failure, title, options in (
            ("node", "Download the node's files", {"node": "pve-b"}),
            ("cluster", "Download the backup", {}),
        ):
            with self.subTest(failure):
                text = self.text(fixture.two_nodes(), failure, title, **options)
                self.assertIn("A node that is installed again has new SSH host keys", text)
                self.assertIn("changes a second time, back to the old one, when the node reboots", text)

    def test_a_lost_node_is_refused_again_after_its_reboot(self) -> None:
        text = self.text(fixture.two_nodes(), "node", "Reboot and check", node="pve-b")

        self.assertIn(self.REFUSED_AGAIN.format("the node"), text)
        self.assertIn("ssh-keygen -R 192.0.2.12, then sign in again", text)

    def test_the_nodes_of_a_lost_cluster_are_refused_again_after_their_reboot(self) -> None:
        text = self.text(fixture.two_nodes(), "cluster", "Check the cluster")

        self.assertIn(self.REFUSED_AGAIN.format("each node"), text)
        self.assertIn("ssh-keygen -R and the node's address, then sign in again", text)

    def test_a_single_node_is_refused_again_too(self) -> None:
        self.assertIn(self.REFUSED_AGAIN.format("the node"), self.text(fixture.solo(), "cluster", "Check the node"))

    def test_a_node_that_is_not_installed_again_keeps_its_key(self) -> None:
        for failure, options in (("database", {"node": "pve-b"}), ("file", {"path": "cluster/pve/storage.cfg"})):
            with self.subTest(failure):
                guide = fixture.guide(fixture.two_nodes(), failure, **options)
                self.assertNotIn("host key changed", render_text(guide))


class ClusterGuideTest(unittest.TestCase):
    def test_every_node_gets_the_database_with_the_corosync_files(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "cluster")
        step = next(step for step in guide.steps if step.title == "Put the cluster database back")

        self.assertEqual(step.where, "every node")
        self.assertIn("systemctl stop pve-ha-lrm pve-ha-crm pve-cluster corosync", step.commands)
        self.assertTrue(any("cluster/corosync/authkey" in line for line in step.commands))
        self.assertEqual(step.commands[-1], "reboot")

    def test_without_a_database_copy_the_cluster_is_made_again_from_the_tree(self) -> None:
        stored = fixture.two_nodes().without("cluster/config.db")
        guide = fixture.guide(stored, "cluster")
        tree = next(step for step in guide.steps if step.title == "Bring /etc/pve back from the file tree")

        self.assertIn("pvecm create demo", tree.commands)
        self.assertTrue(any("no database copy" in line for line in guide.warnings))

    def test_without_a_usable_database_copy_the_nodes_reboot_between_the_tree_and_the_check(self) -> None:
        # The database step reboots by itself, the file tree needs a step for it
        for case, stored, where, check in (
            ("cluster", fixture.two_nodes().without("cluster/config.db"), "every node", "Check the cluster"),
            ("no key", fixture.two_nodes().without("cluster/corosync/authkey"), "every node", "Check the cluster"),
            ("single node", fixture.solo().without("cluster/config.db"), "pve-solo", "Check the node"),
        ):
            with self.subTest(case):
                steps = fixture.guide(stored, "cluster").steps
                titles = [step.title for step in steps]
                tree = titles.index("Bring /etc/pve back from the file tree")

                self.assertEqual(titles[tree + 1], "Reboot")
                self.assertIn(check, titles[tree + 2 :])
                self.assertEqual(steps[tree + 1].where, where)
                self.assertEqual(steps[tree + 1].commands, ["reboot"])

    def test_a_cluster_made_again_gets_its_qdevice_back_after_the_reboot(self) -> None:
        # The check counts the QDevice's vote. The nodes trust each other's SSH host keys from the reboot on
        guide = fixture.guide(fixture.two_nodes().without("cluster/config.db"), "cluster")
        titles = [step.title for step in guide.steps]
        number = titles.index("Add the QDevice again")
        step, check = guide.steps[number], guide.steps[number + 1]

        self.assertEqual(titles[number - 1], "Reboot")
        self.assertEqual(step.where, "every node, then pve-a")
        self.assertEqual(
            [line for line in step.commands if not line.startswith("#")],
            ["rm -rf /etc/corosync/qdevice", "pvecm qdevice setup 192.0.2.30"],
        )
        self.assertEqual(check.title, "Check the cluster")
        self.assertIn("quorate with 3 votes", " ".join(check.text))

    def test_an_odd_number_of_nodes_needs_force_for_the_qdevice(self) -> None:
        backup = config_guide.Backup(fixture.two_nodes().source(), lambda path: False)
        nodes = list(backup.nodes.values())

        step = config_guide.qdevice_step(backup, [*nodes, nodes[-1]])

        assert step is not None
        self.assertEqual(step.commands[-1], "pvecm qdevice setup 192.0.2.30 --force")

    def test_only_a_cluster_made_again_that_had_a_qdevice_gets_one(self) -> None:
        without = fixture.two_nodes().without("cluster/config.db")
        conf = fixture.COROSYNC.split("quorum {")[0] + "quorum {\n  provider: corosync_votequorum\n}\n"
        without.content["cluster/corosync/corosync.conf"] = conf.encode()
        for case, stored in (
            ("no QDevice", without),
            ("database copy", fixture.two_nodes()),
            ("single node", fixture.solo().without("cluster/config.db")),
        ):
            with self.subTest(case):
                self.assertNotIn("pvecm qdevice setup", render_text(fixture.guide(stored, "cluster")))

    def test_a_guide_with_the_database_copy_reboots_once(self) -> None:
        for stored in (fixture.two_nodes(), fixture.solo()):
            commands = [line for step in fixture.guide(stored, "cluster").steps for line in step.commands]
            self.assertEqual(commands.count("reboot"), 1)

    def test_a_corosync_conf_that_names_no_nodes_is_a_single_node(self) -> None:
        stored = fixture.solo()
        stored.file("cluster/pve/corosync.conf", "totem {\n}\n")
        guide = fixture.guide(stored, "cluster")

        self.assertEqual(guide.title, "Restore guide: node pve-solo is lost")

    def test_a_single_node_has_no_corosync_and_its_tree_goes_into_a_new_database(self) -> None:
        guide = fixture.guide(fixture.solo().without("cluster/config.db"), "cluster")
        tree = next(step for step in guide.steps if step.title == "Bring /etc/pve back from the file tree")

        self.assertIn("pvecm updatecerts", tree.commands)
        # The keys in priv/ belong to the certificates beside it, so neither goes back without the other
        self.assertIn("cp -r /root/pve-tree/. /etc/pve/", tree.commands)
        self.assertIn("priv/ included", " ".join(tree.text))
        self.assertNotIn("corosync", render_text(guide).replace("corosync-qdevice", ""))


class FileGuideTest(unittest.TestCase):
    def test_a_folder_is_compared_whole_and_taken_back_file_by_file(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "file", path="cluster/pve/priv")
        text = render_text(guide)

        self.assertIn("diff -ru /etc/pve/priv /root/abr-file/cluster/pve/priv", text)
        self.assertIn("Holds secrets", text)

    def test_the_database_copy_and_a_path_it_lacks_are_refused(self) -> None:
        with self.assertRaisesRegex(GuideError, "guide for a damaged database"):
            fixture.guide(fixture.two_nodes(), "file", path="cluster/config.db")
        with self.assertRaisesRegex(GuideError, "holds nothing under cluster/pve/nope.cfg"):
            fixture.guide(fixture.two_nodes(), "file", path="cluster/pve/nope.cfg")

    def test_a_reference_file_is_kept_beside_and_edited_after(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "file", path="nodes/pve-a/files/etc/network/interfaces")
        text = render_text(guide)

        self.assertIn("kept for reference", text)
        self.assertIn("cp -a /etc/network/interfaces /etc/network/interfaces.abr-before", text)


class DatabaseGuideTest(unittest.TestCase):
    def test_the_copy_goes_to_the_node_with_a_password_while_its_keys_are_refused(self) -> None:
        for stored, options in ((fixture.two_nodes(), {"node": "pve-b"}), (fixture.solo(), {})):
            guide = fixture.guide(stored, "database", **options)
            step = next(step for step in guide.steps if step.title == "Download the database copy")

            self.assertTrue(step.commands[-1].startswith("scp -o PubkeyAuthentication=no config-db.tar.gz root@"))
            self.assertIn("the node refuses every SSH key of root until its database is back", " ".join(step.text))

    def test_other_guides_copy_to_nodes_that_take_keys(self) -> None:
        for failure, options in (("node", {"node": "pve-b"}), ("cluster", {}), ("file", {"path": "cluster/pve/priv"})):
            self.assertNotIn(
                "PubkeyAuthentication", render_text(fixture.guide(fixture.two_nodes(), failure, **options))
            )

    def test_a_copy_taken_from_the_damaged_node_is_not_used(self) -> None:
        guide = fixture.guide(fixture.two_nodes(taken_from="pve-b"), "database", node="pve-b")

        self.assertIn("The copy in this backup was taken from pve-b itself: use a new backup", guide.warnings)
        choose = next(step for step in guide.steps if step.title == "Choose the database copy")
        self.assertIn("abr job start --name 'Config backup' --wait", choose.commands)

    def test_in_a_cluster_corosync_keeps_running_and_the_corosync_files_stay(self) -> None:
        guide = fixture.guide(fixture.two_nodes(), "database", node="pve-a")
        put = next(step for step in guide.steps if step.title == "Put the copy in place")

        self.assertIn("systemctl stop pve-ha-lrm pve-ha-crm pve-cluster", put.commands)
        self.assertNotIn("authkey", "\n".join(put.commands))

    def test_an_unknown_failure_is_refused(self) -> None:
        with self.assertRaisesRegex(GuideError, "There is no guide for 'disk'; the guides are node, cluster"):
            fixture.guide(fixture.two_nodes(), "disk")


class ReportTest(unittest.TestCase):
    def test_disks_say_what_they_held_and_which_holds_the_system(self) -> None:
        disks = {disk.name: disk for disk in Report(fixture.report_a()).disks()}

        self.assertNotIn("zd0", disks)
        self.assertTrue(disks["sda"].system)
        self.assertEqual(disks["sda"].volume_groups, ["pve"])
        self.assertEqual(disks["sdb"].volume_groups, ["vmdata"])
        self.assertEqual(disks["sdc"].uses, ["mounted at /mnt/backup"])
        zfs = {disk.name: disk for disk in Report(fixture.report_b()).disks()}
        self.assertTrue(zfs["sda"].system)
        self.assertEqual(zfs["nvme0n1"].pools, ["tank"])

    def test_cards_are_told_from_bridges_taps_and_vlans(self) -> None:
        interfaces = Report(fixture.report_a()).interfaces()

        self.assertEqual([item.name for item in interfaces if item.card], ["eno1", "eno2"])
        self.assertEqual(next(item for item in interfaces if item.name == "vmbr1").addresses, ["198.51.100.11/24"])

    def test_the_layout_of_a_pool_is_what_zpool_create_takes(self) -> None:
        pools = {pool.name: pool for pool in Report(fixture.report_b()).pools()}

        self.assertEqual(
            pools["tank"].layout,
            ["mirror", "ata-WDC_WD40EFRX_WD-B2", "ata-WDC_WD40EFRX_WD-C2", "log", "nvme-SAMSUNG_NVME_980_N1"],
        )
        self.assertEqual((pools["tank"].size, pools["tank"].health), ("3.62T", "ONLINE"))

    def test_volumes_and_thin_pools_come_from_the_lvm_tables(self) -> None:
        report = Report(fixture.report_a())
        volumes = {volume.name: volume for volume in report.logical_volumes()}

        self.assertEqual(report.physical_volumes(), {"/dev/sda3": "pve", "/dev/sdb": "vmdata"})
        self.assertTrue(volumes["vmthin"].thin_pool)
        self.assertEqual(volumes["vm-200-disk-0"].pool, "data")

    def test_a_command_that_failed_or_is_missing_gives_nothing(self) -> None:
        report = Report({"commands": [{"argv": ["zpool", "status"], "status": 1, "stdout": "garbage"}]})

        self.assertEqual(report.pools(), [])
        self.assertEqual(report.disks(), [])
        self.assertEqual(report.versions(), {})
        self.assertIsNone(Report.from_bytes(b"not json"))

    def test_only_the_accounts_people_use(self) -> None:
        self.assertEqual([account["name"] for account in Report(fixture.report_a()).user_accounts()], ["ops"])


class ClusterFilesTest(unittest.TestCase):
    def test_corosync_gives_the_nodes_their_links_and_the_qdevice(self) -> None:
        corosync = parse_corosync(fixture.COROSYNC)

        self.assertEqual(corosync.cluster_name, "demo")
        self.assertEqual(corosync.node("pve-b").addresses, ["192.0.2.12", "198.51.100.12"])
        self.assertEqual(corosync.qdevice, {"host": "192.0.2.30", "model": "net", "algorithm": "ffsplit", "votes": "1"})

    def test_storages_with_their_nodes_and_flags(self) -> None:
        storages = {storage.id: storage for storage in parse_storage_cfg(fixture.STORAGE)}

        self.assertEqual(storages["tank"].nodes, ["pve-b"])
        self.assertTrue(storages["local"].on("pve-a"))
        self.assertFalse(storages["iso"].local)
        self.assertEqual(storages["backup"].options["is_mountpoint"], "1")

    def test_pam_users_but_root(self) -> None:
        self.assertEqual(pam_users(fixture.USERS), ["ops"])


class CommandTest(unittest.TestCase):
    def test_words_are_quoted_and_long_commands_continue_on_the_next_line(self) -> None:
        self.assertEqual(
            command(["abr", "job", "start", "--name", "Config backup"]), "abr job start --name 'Config backup'"
        )
        long = command(["tar", "-xzpf", "archive.tar.gz", *[f"nodes/pve-a/files/etc/file-{n}" for n in range(6)]])
        self.assertTrue(all(len(line) <= 96 for line in long.splitlines()))
        self.assertTrue(long.splitlines()[0].endswith(" \\"))
        self.assertEqual(pipeline("ip -br link", "sort"), "ip -br link | sort")

    def test_a_folder_stands_for_its_files_with_a_few_links_left_out(self) -> None:
        every = {
            "etc/ssh/sshd_config": Item("etc/ssh/sshd_config"),
            "etc/ssh/key": Item("etc/ssh/key"),
            "etc/ssh/ssh_config.d/link": Item("etc/ssh/ssh_config.d/link", "link", link="/usr/lib/x"),
            "etc/zfs/zpool.cache": Item("etc/zfs/zpool.cache"),
            "etc/zfs/zfs-functions": Item("etc/zfs/zfs-functions"),
        }
        chosen = {"etc/ssh/sshd_config", "etc/ssh/key", "etc/zfs/zfs-functions"}

        self.assertEqual(
            config_guide._compact(chosen, every),
            (["etc/ssh", "etc/zfs/zfs-functions"], ["etc/ssh/ssh_config.d/link"]),
        )


if __name__ == "__main__":
    unittest.main()
