# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The CLI's inventory-backup jobs and abr inventory-backup against the real API (in memory)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.cli.commands import repository_commands
from python.cli.exit_codes import PERMISSION_DENIED, VALIDATION_FAILED
from python.srv.core.mongo_db_wrapper import JOBS, TASKS
from python.srv.services import rbac
from python.tests.cli import test_rbac_cli
from python.tests.srv.inventory_backup.reading_fixture import PASSWORD, InventoryBackupFixture

FIRST = "abr-inventory-pve-1-20261210T020000Z-job-cfg-1"
SECOND = "abr-inventory-pve-1-20261211T020000Z-job-cfg-1"


class InventoryBackupCliCase(InventoryBackupFixture, test_rbac_cli.CliApiCase):
    def setUp(self) -> None:
        super().setUp()
        self.install()

    def cli(self, *argv: str, role: str = rbac.ADMINISTRATOR, password: str = PASSWORD) -> tuple[int, str, str]:
        with patch.dict(os.environ, {"ABR_INVENTORY_BACKUP_PASSWORD": password}):
            return self.run_cli(role, *argv)

    def job(self) -> dict:
        return next(job for job in JOBS.values() if job.get("job_type") == "inventory-backup")


class JobCommandTest(InventoryBackupCliCase):
    def test_a_job_is_made_with_the_repositories_of_the_inventorys_backup_jobs_and_a_daily_schedule(self) -> None:
        code, out, err = self.cli(
            "job", "create-inventory-backup", "--name", "Lab config", "--inventory", "lab cluster"
        )

        self.assertEqual(code, 0, err)
        self.assertIn("inventory-backup", out)
        settings = self.job()["inventory_backup"]
        self.assertEqual(settings["repository_ids"], ["r1"])
        self.assertEqual(self.job()["schedule"]["time"], "02:00")
        self.assertNotIn(PASSWORD, out + err)

    def test_the_recovery_key_is_printed_once_and_kept_nowhere(self) -> None:
        code, out, err = self.cli(
            "job",
            "create-inventory-backup",
            "--name",
            "Lab config",
            "--inventory",
            "lab cluster",
            "--repo",
            "Main",
            "--repo",
            "Offsite",
            "--keep",
            "30",
            "--recovery-key",
        )

        self.assertEqual(code, 0, err)
        key = out.strip().splitlines()[-1]
        self.assertTrue(key.startswith("abrk1-"), out)
        self.assertNotIn(key, json.dumps(self.job()))
        self.assertEqual(self.job()["inventory_backup"]["keep"], 30)
        _, info, _ = self.cli("--output", "json", "job", "info", "--name", "Lab config")
        self.assertNotIn(key, info)
        self.assertTrue(json.loads(info)["inventory_backup"]["recovery_key"])

    def test_an_edit_takes_the_count_the_recovery_key_and_the_password(self) -> None:
        self.cli("job", "create-inventory-backup", "--name", "Lab config", "--inventory", "lab cluster")

        code, out, err = self.cli(
            "job",
            "edit",
            "--name",
            "Lab config",
            "--keep",
            "7",
            "--new-recovery-key",
            "--set-password",
            password="a new password",
        )

        self.assertEqual(code, 0, err)
        self.assertIn("abrk1-", out)
        settings = self.job()["inventory_backup"]
        self.assertEqual((settings["keep"], settings["encryption_key"]), (7, "a new password"))
        self.assertTrue(settings["recovery_public"])
        self.assertEqual(self.cli("job", "edit", "--name", "Lab config", "--no-recovery-key")[0], 0)
        self.assertEqual(self.job()["inventory_backup"]["recovery_public"], "")

    def test_a_role_that_cannot_open_its_backups_may_neither_run_prune_key_nor_delete_one(self) -> None:
        self.cli("job", "create-inventory-backup", "--name", "Lab config", "--inventory", "lab cluster")
        actions = (
            ("job", "start", "--name", "Lab config"),
            ("job", "retention", "--name", "Lab config", "--dry-run"),
            ("job", "key", "add", "--name", "Lab config", "--encryption-key", "a-key"),
            ("job", "delete", "--name", "Lab config", "--yes"),
        )
        engine = "python.srv.services.engine."
        with (
            patch(f"{engine}job_start.start_job_record") as start,
            patch(f"{engine}chain_retention.run_job_retention") as retention,
            patch("python.srv.services.backup_keys.add_job_keys") as keys,
            patch(f"{engine}job_admin.delete_job_record") as delete,
        ):
            for role in (rbac.BACKUP_ADMINISTRATOR, rbac.BACKUP_OPERATOR):
                for action in actions:
                    with self.subTest(role=role, action=action[1]):
                        code, _out, err = self.cli(*action, role=role)
                        self.assertEqual(code, PERMISSION_DENIED, err)
                        if role == rbac.BACKUP_ADMINISTRATOR or action[1] == "start":
                            self.assertIn("inventory_backup.open", err)

        for engine_call in (start, retention, keys, delete):
            engine_call.assert_not_called()
        self.assertEqual(self.job()["name"], "Lab config")

    def test_the_administrator_runs_and_deletes_one_and_a_backup_job_needs_no_inventory_right(self) -> None:
        self.cli("job", "create-inventory-backup", "--name", "Lab config", "--inventory", "lab cluster")
        job_id = self.job()["id"]
        with patch("python.srv.services.engine.job_start.start_job_record", return_value={"job": {"id": job_id}, "items": []}) as start:
            code, _out, err = self.cli("job", "start", "--name", "Lab config")
            self.assertEqual(code, 0, err)
            start.assert_called_once()

            code, _out, err = self.cli("job", "start", "--name", "Lab VMs", role=rbac.BACKUP_OPERATOR)
            self.assertEqual(code, 0, err)

        code, _out, err = self.cli("job", "delete", "--name", "Lab config", "--yes")
        self.assertEqual(code, 0, err)
        self.assertNotIn(job_id, JOBS)

    def test_only_a_role_that_opens_its_backups_stops_a_run_of_one(self) -> None:
        self.cli("job", "create-inventory-backup", "--name", "Lab config", "--inventory", "lab cluster")
        for task_id, task_type in (("run-1", "inventory-backup"), ("run-2", "backup")):
            TASKS[task_id] = {"id": task_id, "task_type": task_type, "status": "queued", "job_id": self.job()["id"], "logs": []}

        for role in (rbac.BACKUP_ADMINISTRATOR, rbac.BACKUP_OPERATOR):
            code, _out, err = self.cli("session", "stop", "--id", "run-1", role=role)
            self.assertEqual(code, PERMISSION_DENIED, err)
            self.assertIn("inventory_backup.open", err)
        self.assertEqual(TASKS.get("run-1")["status"], "queued")

        code, _out, err = self.cli("session", "stop", "--id", "run-2", role=rbac.BACKUP_OPERATOR)
        self.assertEqual(code, 0, err)
        code, _out, err = self.cli("session", "stop", "--id", "run-1")
        self.assertEqual(code, 0, err)
        self.assertNotEqual(TASKS.get("run-1")["status"], "queued")

    def test_the_job_list_shows_every_repository_and_no_vms(self) -> None:
        self.cli(
            "job",
            "create-inventory-backup",
            "--name",
            "Lab config",
            "--inventory",
            "lab cluster",
            "--repo",
            "Main",
            "--repo",
            "Offsite",
        )

        code, out, err = self.cli("job", "list")

        self.assertEqual(code, 0, err)
        row = next(line for line in out.splitlines() if "Lab config" in line)
        # TYPE, INVENTORY, REPOSITORY, VMS, COMPRESSION and ENCRYPTED
        self.assertEqual(
            re.split(r"\s{2,}", row.strip())[2:8],
            ["inventory-backup", "lab cluster", "Main, Offsite", "-", "-", "True"],
        )

    def test_the_options_of_an_inventory_backup_job_are_refused_for_a_backup_job(self) -> None:
        code, _out, err = self.cli("job", "edit", "--name", "Lab VMs", "--keep", "7")

        self.assertNotEqual(code, 0)
        self.assertIn("--keep applies to config-backup and inventory-backup jobs only", err)

    def test_a_backup_administrator_may_neither_make_nor_change_one(self) -> None:
        code, _out, err = self.cli(
            "job",
            "create-inventory-backup",
            "--name",
            "Lab config",
            "--inventory",
            "lab cluster",
            role=rbac.BACKUP_ADMINISTRATOR,
        )
        self.assertEqual(code, PERMISSION_DENIED, err)
        self.assertIn("inventory_backup.open", err)

        self.cli("job", "create-inventory-backup", "--name", "Lab config", "--inventory", "lab cluster")
        code, _out, err = self.cli("job", "edit", "--name", "Lab config", "--disabled", role=rbac.BACKUP_ADMINISTRATOR)
        self.assertEqual(code, PERMISSION_DENIED, err)


class ReadingCommandTest(InventoryBackupCliCase):
    def setUp(self) -> None:
        super().setUp()
        self.cli(
            "job",
            "create-inventory-backup",
            "--name",
            "Lab config",
            "--inventory",
            "lab cluster",
            "--repo",
            "Main",
            "--repo",
            "Offsite",
        )
        self.run_job(self.job()["id"])
        self.change_cluster(
            **{
                "storage.cfg": b"dir: local\n\tpath /var/lib/vz\n\ndir: backup\n\tpath /mnt/backup\n",
                "authkey": b"n" * 256,
            }
        )
        self.run_job(self.job()["id"])

    def test_the_list_shows_each_copy_with_its_cluster_and_nodes(self) -> None:
        code, out, err = self.cli("inventory-backup", "list", "--inventory", "lab cluster")

        self.assertEqual(code, 0, err)
        self.assertEqual(out.count(SECOND), 2)
        self.assertIn("abrc0", out)
        self.assertIn("pve-a, pve-b", out)

    def test_show_finds_the_newest_backup_of_an_inventory_and_says_where_else_it_is(self) -> None:
        code, out, err = self.cli("--output", "json", "inventory-backup", "show", "--inventory", "lab cluster")

        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["name"], SECOND)
        self.assertIn(f"Reading {SECOND} from repository Main; it is also in Offsite", err)

    def test_verify_opens_with_the_jobs_password_and_fails_on_a_damaged_backup(self) -> None:
        code, out, err = self.cli("inventory-backup", "verify", "--name", FIRST, "--repo", "Main")
        self.assertEqual(code, 0, err)
        self.assertIn("match the manifest", out)

        path = self.root / "r1" / ".abr-inventory" / f"{FIRST}.abrm"
        path.write_bytes(path.read_bytes()[:-200] + b"A" * 198 + b'"}')
        code, out, err = self.cli("inventory-backup", "verify", "--name", FIRST, "--repo", "Main")
        self.assertEqual(code, VALIDATION_FAILED, out + err)
        self.assertIn("is damaged", out)

    def test_a_wrong_password_given_with_the_flag_is_refused(self) -> None:
        code, _out, err = self.cli(
            "inventory-backup", "verify", "--inventory", "lab cluster", "--password", password="not it at all"
        )

        self.assertNotEqual(code, 0)
        self.assertIn("cannot be opened: The password is not the one of this backup", err)
        self.assertNotIn("Give it with --password", err)

    def test_without_a_password_that_opens_it_the_error_names_the_flag(self) -> None:
        self.cli("job", "edit", "--name", "Lab config", "--set-password", password="another password")

        code, _out, err = self.cli("inventory-backup", "verify", "--name", FIRST, "--repo", "Main")
        self.assertNotEqual(code, 0)
        self.assertIn(f"No password of this server's inventory-backup jobs opens inventory backup {FIRST}", err)
        self.assertIn("Give it with --password, which reads ABR_INVENTORY_BACKUP_PASSWORD or asks for it.", err)

        del JOBS[self.job()["id"]]
        code, _out, err = self.cli("inventory-backup", "files", "--name", FIRST, "--repo", "Main")
        self.assertNotEqual(code, 0)
        self.assertIn("no inventory-backup job of this server backs up its inventory. Give it with --password", err)

    def test_files_marks_the_ones_that_hold_secrets(self) -> None:
        code, out, err = self.cli(
            "--output", "json", "inventory-backup", "files", "--inventory", "lab cluster", "--path", "cluster/corosync"
        )

        self.assertEqual(code, 0, err)
        items = {item["path"]: item["secret"] for item in json.loads(out)["items"]}
        self.assertEqual(items, {"cluster/corosync/authkey": True, "cluster/corosync/corosync.conf": False})

    def test_extract_unpacks_inside_the_folder_and_leaves_out_a_link_that_leads_out(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config"

        code, out, err = self.cli(
            "--output",
            "json",
            "inventory-backup",
            "extract",
            "--inventory",
            "lab cluster",
            "--path",
            "nodes/pve-a",
            "--path",
            "cluster/pve",
            "--target",
            str(folder),
        )

        self.assertEqual(code, 0, err)
        answer = json.loads(out)
        self.assertEqual(answer["left_out"], ["nodes/pve-a/files/root/.ssh/authorized_keys"])
        hosts = folder / "nodes/pve-a/files/etc/hosts"
        self.assertEqual(hosts.read_text(), "127.0.0.1 localhost\n10.0.0.1 pve-a\n")
        self.assertEqual(stat.S_IMODE(hosts.stat().st_mode), 0o640)
        self.assertEqual(os.readlink(folder / "cluster/pve/local"), "nodes/pve-a")
        self.assertFalse(list(folder.glob(".abr-download-*")))

    def test_extract_keeps_the_tar_and_will_not_replace_a_file_unasked(self) -> None:
        archive = Path(self.enterContext(tempfile.TemporaryDirectory())) / "lab.tar.gz"

        self.assertEqual(
            self.cli("inventory-backup", "extract", "--inventory", "lab cluster", "--archive", str(archive))[0], 0
        )
        self.assertGreater(archive.stat().st_size, 100)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        code, _out, err = self.cli(
            "inventory-backup", "extract", "--inventory", "lab cluster", "--archive", str(archive)
        )
        self.assertNotEqual(code, 0)
        self.assertIn("--force", err)

    def test_diff_shows_the_changed_lines_and_hides_the_secrets(self) -> None:
        code, out, err = self.cli("inventory-backup", "diff", "--inventory", "lab cluster", "--repo", "Main")

        self.assertEqual(code, 0, err)
        self.assertIn(f"From {FIRST} (Main)", out)
        self.assertIn("+dir: backup", out)
        self.assertIn("cluster/corosync/authkey: content, holds secrets, content not shown", out)
        self.assertNotIn("nnnn", out)

    def test_diff_names_a_file_that_changes_on_every_run_and_shows_it_by_path(self) -> None:
        self.change_cluster(**{"ha/manager_status": b'{"timestamp": 1}'})
        self.run_job("cfg-1")
        self.change_cluster(**{"ha/manager_status": b'{"timestamp": 2}'})
        self.run_job("cfg-1")
        diff = ("inventory-backup", "diff", "--inventory", "lab cluster", "--repo", "Main")
        status = "cluster/pve/ha/manager_status"

        code, out, err = self.cli(*diff)
        self.assertEqual(code, 0, err)
        self.assertIn(f"{status}: content, changes on every run, lines left out", out)
        self.assertIn("shown when --path names it", out)
        self.assertNotIn("timestamp", out)

        code, out, err = self.cli(*diff, "--path", status)
        self.assertEqual(code, 0, err)
        self.assertIn('+{"timestamp": 2}', out)
        self.assertNotIn("shown when --path names it", out)

    def test_the_audit_masks_the_password_and_names_the_backup(self) -> None:
        self.cli("inventory-backup", "verify", "--name", FIRST, "--repo", "Main", "--password")

        [entry] = self.audit(function_id="inventory_backup.open", command="inventory-backup verify")
        self.assertEqual(entry["details"]["backup"], FIRST)
        self.assertNotIn(PASSWORD, json.dumps(entry))

    def test_guide_prints_the_steps_for_the_node(self) -> None:
        code, out, err = self.cli(
            "inventory-backup", "guide", "node", "--node", "pve-b", "--inventory", "lab cluster", "--repo", "Main"
        )

        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Restore guide: node pve-b is lost\n"), out[:200])
        self.assertIn(f"abr inventory-backup extract --name {SECOND} --repo Main", out)
        self.assertIn("--path nodes/pve-b --archive pve-b-config.tar.gz", out)
        self.assertIn("pvecm delnode pve-b", out)
        self.assertNotIn(PASSWORD, out + err)

    def test_guide_gives_the_steps_as_data_and_names_the_failure_in_the_audit(self) -> None:
        code, out, err = self.cli(
            "--output",
            "json",
            "inventory-backup",
            "guide",
            "file",
            "--inventory",
            "lab cluster",
            "--repo",
            "Main",
            "--path",
            "cluster/pve/storage.cfg",
        )

        self.assertEqual(code, 0, err)
        guide = json.loads(out)
        self.assertEqual(guide["failure"], "file")
        self.assertEqual(guide["steps"][0]["title"], "Download it")
        [entry] = self.audit(function_id="inventory_backup.open", command="inventory-backup guide")
        self.assertEqual(entry["details"]["path"], "cluster/pve/storage.cfg")

    def test_guide_refuses_a_node_the_backup_lacks(self) -> None:
        code, _out, err = self.cli(
            "inventory-backup", "guide", "database", "--node", "pve-z", "--inventory", "lab cluster", "--repo", "Main"
        )

        self.assertNotEqual(code, 0)
        self.assertIn("holds no node pve-z", err)

    def test_an_auditor_may_neither_list_nor_open_them(self) -> None:
        for argv in (("inventory-backup", "list"), ("inventory-backup", "verify", "--name", FIRST, "--repo", "Main")):
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv, role=rbac.AUDITOR)[0], PERMISSION_DENIED)


class JobDefinitionsTest(unittest.TestCase):
    """abr repo show-jobs: each job of the definitions a repository holds, in the words of its type."""

    DOCUMENT = {
        "created_at": "2026-12-18T10:00:00Z",
        "inventories": [{"id": "pve-1", "name": "lab cluster", "kind": "proxmox-ve", "address": "192.0.2.10"}],
        "repositories": [{"id": "r1", "name": "Main"}, {"id": "r2", "name": "Offsite"}],
        "jobs": [
            {
                "name": "Lab VMs",
                "job_type": "backup",
                "enabled": True,
                "inventory_id": "pve-1",
                "vm_ids": ["100", "101"],
                "repo_id": "r1",
                "retention_days": 14,
            },
            {
                "name": "Lab config",
                "job_type": "inventory-backup",
                "enabled": True,
                "inventory_id": "pve-1",
                "repo_id": "r1",
                "inventory_backup": {"repository_ids": ["r1", "r2"], "keep": 14},
            },
            {
                "name": "Catalog",
                "job_type": "config-backup",
                "enabled": False,
                "repo_id": "r2",
                "config_backup": {"repository_ids": ["r2"]},
            },
        ],
    }

    def test_each_job_says_what_it_backs_up_where_to_and_what_it_keeps(self) -> None:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            repository_commands._print_job_definitions(
                {"servers": [{"own": True, "documents": 1, "newest": self.DOCUMENT}]}
            )

        lines = printed.getvalue().splitlines()
        self.assertEqual(
            lines[1:4],
            [
                "  Job Lab VMs (backup, enabled): 2 VM(s) of lab cluster to Main, retention 14 day(s)",
                "  Job Lab config (inventory-backup, enabled): configuration of lab cluster to Main, Offsite, "
                "the newest 14 kept",
                "  Job Catalog (config-backup, disabled): the server's catalog to Offsite",
            ],
        )
