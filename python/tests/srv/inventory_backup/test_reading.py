# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Reading inventory backups where a job stored them: listing, envelopes, opening, verifying, files, export, diff."""

from __future__ import annotations

import base64
import io
import json
import shutil
import tarfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.core.storage_tool import StorageToolError
from python.srv.plugins.pve.config_provider import PveConfigProvider
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import job_admin
from python.srv.services.inventory_backup import reading
from python.srv.services.inventory_backup.provider import looks_secret
from python.tests.srv.inventory_backup.reading_fixture import PASSWORD, InventoryBackupFixture

FIRST = "abr-inventory-pve-1-20261210T020000Z-job-cfg-1"
SECOND = "abr-inventory-pve-1-20261211T020000Z-job-cfg-1"
STORAGE_CFG = "cluster/pve/storage.cfg"


class ReadingTestCase(InventoryBackupFixture, unittest.TestCase):
    def setUp(self) -> None:
        self.install()
        self.job = self.create_job()

    def refused(self, code: str, call, *args: Any) -> ApiError:
        with self.assertRaises(ApiError) as raised:
            call(*args)
        self.assertEqual(raised.exception.code, code, raised.exception.message)
        return raised.exception


class ListingTest(ReadingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run_job(self.job["id"])
        self.run_job(self.job["id"])

    def test_the_backups_of_every_repository_are_listed_newest_first_with_their_envelopes(self) -> None:
        listing = reading.list_backups({})

        self.assertEqual(
            [(item["created_at"], item["repository_name"]) for item in listing["items"]],
            [
                ("2026-12-11T02:00:00Z", "Main"),
                ("2026-12-11T02:00:00Z", "Offsite"),
                ("2026-12-10T02:00:00Z", "Main"),
                ("2026-12-10T02:00:00Z", "Offsite"),
            ],
        )
        newest = listing["items"][1]
        self.assertEqual(newest["name"], SECOND)
        self.assertEqual((newest["inventory_name"], newest["cluster_name"]), ("lab cluster", "abrc0"))
        self.assertEqual(newest["node_names"], ["pve-a", "pve-b"])
        self.assertEqual((newest["partial"], newest["this_server"]), (False, True))
        self.assertEqual(newest["opens_with"], ["password"])
        self.assertTrue(newest["location"].endswith(f"/r2/.abr-inventory/{SECOND}.abrm"))
        self.assertEqual(
            listing["repositories"],
            [
                {"id": "r1", "name": "Main", "status": "ok", "backups": 2},
                {"id": "r2", "name": "Offsite", "status": "ok", "backups": 2},
            ],
        )

    def test_the_slots_of_the_envelope_are_never_shown(self) -> None:
        item = reading.show_backup("r1", SECOND)

        self.assertNotIn("encryption", item)
        self.assertNotIn("wrapped_key", json.dumps(item))

    def test_a_listing_by_inventory_takes_an_id_the_catalog_no_longer_holds(self) -> None:
        self.assertEqual(len(reading.list_backups({"inventory": "lab cluster", "repo": "Main"})["items"]), 2)
        self.assertEqual(reading.list_backups({"inventory_id": "gone-1"})["items"], [])

        from python.srv.core.mongo_db_wrapper import HYPERVISORS

        HYPERVISORS.clear()
        items = reading.list_backups({"inventory_id": "pve-1", "repo_id": "r1"})["items"]
        self.assertEqual([item["inventory_in_catalog"] for item in items], [False, False])
        self.assertEqual([item["inventory_name"] for item in items], ["lab cluster", "lab cluster"])

    def test_an_envelope_is_read_once_and_a_brief_listing_reads_none(self) -> None:
        reading.list_backups({})
        reading.list_backups({})
        self.assertEqual(len(self.loads), 4)

        reading.forget_envelopes()
        brief = reading.list_backups({"details": False})
        self.assertEqual(len(self.loads), 4)
        self.assertNotIn("cluster_name", brief["items"][0])

    def test_a_repository_that_cannot_be_listed_is_named_and_the_others_are_listed(self) -> None:
        names = self.storage.names

        def listing(repository: dict[str, Any], abr_path: str | None = None, **options: Any):
            if repository["id"] == "r2":
                raise StorageToolError("the share is gone")
            return names(repository, abr_path, **options)

        with patch("python.srv.services.inventory_backup.store.list_repository_names", listing):
            answer = reading.list_backups({})

        self.assertEqual({item["repository_name"] for item in answer["items"]}, {"Main"})
        self.assertEqual(
            answer["repositories"][1],
            {"id": "r2", "name": "Offsite", "status": "unavailable", "error": "the share is gone"},
        )

    def test_a_backup_the_repository_does_not_hold_is_not_found(self) -> None:
        self.refused("inventory_backup_not_found", reading.show_backup, "r1", "abr-inventory-pve-1-20261201T020000Z")
        self.refused("invalid_argument", reading.show_backup, "r1", "abr-config-backup")


class OpeningTest(ReadingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run_job(self.job["id"])

    def test_without_a_password_the_password_of_the_inventorys_job_opens_it(self) -> None:
        answer = reading.verify_backup("r1", FIRST, {})

        self.assertEqual((answer["result"], answer["opened_with"]), ("ok", "job_password"))

    def test_the_password_given_opens_it_and_a_wrong_one_is_refused(self) -> None:
        self.assertEqual(reading.verify_backup("r1", FIRST, {"password": PASSWORD})["opened_with"], "password")

        error = self.refused("wrong_password", reading.verify_backup, "r1", FIRST, {"password": "not the password"})
        self.assertIn("The password is not the one of this backup", error.message)

    def test_the_recovery_key_opens_the_backups_made_while_the_job_had_one(self) -> None:
        key = job_admin.edit_job_record(self.job["id"], {"recovery_key": True})["new_recovery_key"]
        self.run_job(self.job["id"])

        self.assertEqual(reading.verify_backup("r1", SECOND, {"password": key})["opened_with"], "recovery_key")
        self.refused("wrong_password", reading.verify_backup, "r1", FIRST, {"password": key})

    def test_an_old_backup_needs_the_old_password_once_the_job_has_another(self) -> None:
        job_admin.edit_job_record(self.job["id"], {"password": "a new and longer password"})

        error = self.refused("wrong_password", reading.verify_backup, "r1", FIRST, {})
        self.assertIn("give the password it was made with", error.message)
        self.assertEqual(reading.verify_backup("r1", FIRST, {"password": PASSWORD})["result"], "ok")

    def test_without_a_job_of_the_inventory_the_password_is_asked_for(self) -> None:
        job_admin.delete_job_record(self.job["id"])

        self.refused("password_required", reading.verify_backup, "r1", FIRST, {})


class VerifyTest(ReadingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run_job(self.job["id"])

    def test_a_whole_backup_verifies_with_its_counts(self) -> None:
        answer = reading.verify_backup("r1", FIRST, {})

        self.assertEqual(answer["result"], "ok")
        self.assertEqual(answer["problems"], [])
        self.assertGreater(answer["files"], 10)
        self.assertEqual(answer["partial"], False)

    def test_a_changed_byte_is_damage_and_not_an_error(self) -> None:
        path = self.root / "r1" / ".abr-inventory" / f"{FIRST}.abrm"
        document = json.loads(path.read_text())
        archive = bytearray(base64.b64decode(document["archive_base64"]))
        archive[len(archive) // 2] ^= 1
        document["archive_base64"] = base64.b64encode(bytes(archive)).decode()
        path.write_text(json.dumps(document))

        answer = reading.verify_backup("r1", FIRST, {})

        self.assertEqual(answer["result"], "damaged")
        self.assertEqual(len(answer["problems"]), 1)
        self.assertEqual(reading.verify_backup("r2", FIRST, {})["result"], "ok")


class FilesTest(ReadingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run_job(self.job["id"])

    def test_the_members_are_listed_with_the_ones_that_hold_secrets_marked(self) -> None:
        items = {item["path"]: item for item in reading.list_files("r1", FIRST, {})["items"]}

        secret = sorted(path for path, item in items.items() if item["secret"])
        self.assertEqual(secret, ["cluster/config.db", "cluster/corosync/authkey", "cluster/pve/priv/authorized_keys"])
        self.assertEqual(items[STORAGE_CFG]["mode"], 0o640)
        self.assertEqual(items["nodes/pve-a/files/etc/hosts"]["how"], "restore")
        self.assertEqual(
            items["cluster/pve/local"],
            {"path": "cluster/pve/local", "type": "link", "link": "nodes/pve-a", "secret": False},
        )

    def test_paths_select_members_and_a_path_that_selects_nothing_is_refused(self) -> None:
        items = reading.list_files("r1", FIRST, {"paths": ["nodes/pve-b"]})["items"]
        self.assertTrue(items and all(item["path"].startswith("nodes/pve-b/") for item in items))
        # Slashes around a path are taken off, as a path of the node would be typed
        self.assertEqual(reading.list_files("r1", FIRST, {"paths": ["/nodes/pve-b/"]})["items"], items)

        for paths in (["nodes/pve-c"], ["../etc"], ["nodes//pve-b"]):
            with self.subTest(paths=paths):
                self.refused("invalid_argument", reading.list_files, "r1", FIRST, {"paths": paths})


class ExportTest(ReadingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run_job(self.job["id"])

    def test_the_export_is_a_tar_of_the_selected_members_with_their_modes_and_links(self) -> None:
        export = reading.export_backup("r1", FIRST, {"paths": ["cluster/pve"]})
        self.addCleanup(shutil.rmtree, export.folder, ignore_errors=True)

        with tarfile.open(export.path, mode="r:gz") as tar:
            members = {member.name: member for member in tar}
            storage = tar.extractfile(members[STORAGE_CFG]).read()
        self.assertTrue(all(name.startswith("cluster/pve/") for name in members))
        self.assertEqual(storage, self.cluster.pve_files["storage.cfg"])
        self.assertEqual((members[STORAGE_CFG].mode, members[STORAGE_CFG].gid), (0o640, 33))
        self.assertEqual(members["cluster/pve/local"].linkname, "nodes/pve-a")
        self.assertEqual((export.extraction.files, export.extraction.links), (len(members) - 1, 1))

    def test_only_the_tar_is_left_on_the_server_while_it_is_sent(self) -> None:
        export = reading.export_backup("r1", FIRST, {})
        self.addCleanup(shutil.rmtree, export.folder, ignore_errors=True)

        self.assertEqual([path.name for path in export.folder.iterdir()], [f"{FIRST}.tar.gz"])
        self.assertEqual(export.folder.stat().st_mode & 0o777, 0o700)

    def test_a_refused_export_leaves_nothing_behind(self) -> None:
        before = set(Path(reading.tempfile.gettempdir()).glob("abr-inventory-export-*"))
        self.refused("wrong_password", reading.export_backup, "r1", FIRST, {"password": "not the password"})
        self.assertEqual(set(Path(reading.tempfile.gettempdir()).glob("abr-inventory-export-*")), before)


class DiffTest(ReadingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run_job(self.job["id"])
        self.change_cluster(
            **{
                "storage.cfg": b"dir: local\n\tpath /var/lib/vz\n\ndir: backup\n\tpath /mnt/backup\n",
                "datacenter.cfg": None,
                "ha/groups.cfg": b"group: first\n\tnodes pve-a\n",
                "authkey": b"n" * 256,
            }
        )
        self.run_job(self.job["id"])

    def test_the_newest_backup_is_compared_with_the_one_before_it(self) -> None:
        answer = reading.diff_backups("r1", SECOND, {})

        self.assertEqual((answer["from"]["name"], answer["to"]["name"]), (FIRST, SECOND))
        self.assertEqual([entry["path"] for entry in answer["added"]], ["cluster/pve/ha/groups.cfg"])
        self.assertEqual([entry["path"] for entry in answer["removed"]], ["cluster/pve/datacenter.cfg"])
        changed = {entry["path"]: entry for entry in answer["changed"]}
        self.assertEqual(set(changed), {STORAGE_CFG, "cluster/corosync/authkey", "cluster/config.db"})
        self.assertIn("+dir: backup", changed[STORAGE_CFG]["diff"])
        self.assertEqual(changed[STORAGE_CFG]["what"], ["content"])
        self.assertGreater(answer["unchanged"], 5)

    def test_a_file_that_holds_secrets_shows_neither_its_size_nor_its_lines(self) -> None:
        answer = reading.diff_backups("r1", SECOND, {})
        authkey = next(entry for entry in answer["changed"] if entry["path"] == "cluster/corosync/authkey")

        self.assertEqual(
            authkey, {"path": "cluster/corosync/authkey", "type": "file", "secret": True, "what": ["content"]}
        )
        self.assertNotIn("nnnn", json.dumps(answer))

    def test_the_order_is_from_the_older_whichever_is_named_first(self) -> None:
        answer = reading.diff_backups("r2", FIRST, {"other": SECOND, "content": False})

        self.assertEqual((answer["from"]["name"], answer["to"]["name"]), (FIRST, SECOND))
        self.assertTrue(all("diff" not in entry for entry in answer["changed"]))

    def test_the_other_backup_may_be_in_another_repository(self) -> None:
        answer = reading.diff_backups("r1", SECOND, {"other": SECOND, "other_repository_id": "r2"})

        self.assertEqual((answer["added"], answer["removed"], answer["changed"]), ([], [], []))

    def test_the_first_backup_has_none_before_it_and_none_is_compared_with_itself(self) -> None:
        self.refused("no_earlier_backup", reading.diff_backups, "r1", FIRST, {})
        self.refused("invalid_argument", reading.diff_backups, "r1", SECOND, {"other": SECOND})

    def test_paths_limit_the_comparison_also_to_a_file_only_the_older_holds(self) -> None:
        answer = reading.diff_backups("r1", SECOND, {"paths": [STORAGE_CFG, "cluster/pve/datacenter.cfg"]})

        self.assertEqual([entry["path"] for entry in answer["changed"]], [STORAGE_CFG])
        self.assertEqual([entry["path"] for entry in answer["removed"]], ["cluster/pve/datacenter.cfg"])
        self.assertEqual((answer["added"], answer["unchanged"]), ([], 0))
        self.refused("invalid_argument", reading.diff_backups, "r1", SECOND, {"paths": ["cluster/pve/nope.cfg"]})


class EachRunDiffTest(ReadingTestCase):
    """A file that changes on every run is named, and shows its lines only when it is asked for."""

    STATUS = "cluster/pve/ha/manager_status"

    def setUp(self) -> None:
        super().setUp()
        for second in (10, 20):
            self.change_cluster(**{"ha/manager_status": json.dumps({"timestamp": second}).encode()})
            self.run_job(self.job["id"])

    def entry(self, **payload: object) -> dict:
        answer = reading.diff_backups("r1", SECOND, payload)
        return next(entry for entry in answer["changed"] if entry["path"] == self.STATUS)

    def test_its_lines_are_left_out_of_a_whole_comparison(self) -> None:
        entry = self.entry()

        self.assertTrue(entry["each_run"])
        self.assertEqual(entry["diff_note"], "changes on every run, lines left out")
        self.assertNotIn("diff", entry)

    def test_its_lines_are_shown_when_a_path_names_it(self) -> None:
        self.assertIn('+{"timestamp": 20}', self.entry(paths=[self.STATUS])["diff"])

    def test_the_files_a_proxmox_cluster_writes_all_the_time(self) -> None:
        changes = PveConfigProvider().changes_each_run

        for path in ("nodes/a/report.json", "nodes/a/report.txt", "cluster/pve/nodes/a/lrm_status", self.STATUS):
            self.assertTrue(changes(path), path)
        for path in (STORAGE_CFG, "cluster/pve/ha/resources.cfg", "nodes/a/files/root/report.txt"):
            self.assertFalse(changes(path), path)


class TextDiffTest(unittest.TestCase):
    """Long lines never fill a comparison."""

    def diff(self, before: str, after: str) -> tuple[list[str], str | None]:
        lines, note = reading._text_diff("file", before.encode(), after.encode(), 400)
        self.assertLessEqual(max(map(len, lines), default=0), 450)
        return lines, note

    def test_one_line_of_json_is_compared_value_by_value(self) -> None:
        def report(size: int) -> str:
            commands = [{"argv": [f"command-{n}"], "stdout": "text\n" * 50} for n in range(20)]
            commands.append({"argv": ["df"], "stdout": f"Filesystem Size\nroot {size}G\n"})
            commands.append({"argv": ["lsblk"], "stdout": json.dumps({"disks": ["sda"] * 200, "size": size})})
            return json.dumps({"commands": commands})

        lines, note = self.diff(report(8), report(9))

        changed = [line.strip("+- ,") for line in lines[2:] if line[0] in "+-"]
        self.assertEqual(changed, ['"root 8G"', '"root 9G"', '"size": 8', '"size": 9'])
        self.assertEqual(note, "JSON, compared laid out over lines")

    def test_json_in_another_order_has_no_changed_lines_and_says_so(self) -> None:
        values = {f"key-{number}": number for number in range(100)}
        lines, note = self.diff(json.dumps(values), json.dumps(dict(reversed(values.items()))))

        self.assertEqual(lines, [])
        self.assertIn("the same values in another order or layout", note)

    def test_another_long_line_is_cut(self) -> None:
        lines, note = self.diff("a" * 5000, "b" * 5000)

        self.assertEqual(lines[-1], "+" + "b" * 399 + " ... 4601 more characters")
        self.assertEqual(note, "long lines cut at 400 characters")

    def test_short_lines_stay_as_they_are(self) -> None:
        self.assertEqual(
            self.diff('{"a": 1}', '{"a": 2}'),
            (["--- a/file", "+++ b/file", "@@ -1 +1 @@", '-{"a": 1}', '+{"a": 2}'], None),
        )


class GuideTest(ReadingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run_job(self.job["id"])

    def test_the_guide_is_written_from_the_stored_backup_as_data_and_text(self) -> None:
        guide = reading.guide_backup("r1", FIRST, {"failure": "node", "node": "pve-b"})

        self.assertEqual(guide["name"], FIRST)
        self.assertEqual(guide["opened_with"], "job_password")
        self.assertEqual([failure["id"] for failure in guide["failures"]], ["node", "cluster", "file", "database"])
        self.assertEqual(guide["title"], "Restore guide: node pve-b is lost")
        self.assertIn("pvecm delnode pve-b", guide["text"])
        self.assertIn("abr inventory edit --name 'lab cluster' --password", guide["text"])
        self.assertTrue(all({"title", "where", "text", "commands"} <= set(step) for step in guide["steps"]))

    def test_the_database_guide_names_the_job_to_run(self) -> None:
        guide = reading.guide_backup("r1", FIRST, {"failure": "database", "node": "pve-b"})

        self.assertIn("abr job start --name 'Lab config' --wait", guide["text"])

    def test_a_guide_never_shows_the_content_of_a_key(self) -> None:
        guide = reading.guide_backup("r1", FIRST, {"failure": "cluster"})

        self.assertNotIn("kkkkkkkk", json.dumps(guide))
        self.assertNotIn("AAAA abr", json.dumps(guide))

    def test_an_unknown_failure_node_or_path_is_refused(self) -> None:
        for payload in (
            {"failure": "disk"},
            {"failure": "node", "node": "pve-z"},
            {"failure": "file", "path": "cluster/pve/nope.cfg"},
        ):
            with self.subTest(payload=payload):
                self.refused("invalid_argument", reading.guide_backup, "r1", FIRST, payload)

    def test_a_wrong_password_is_refused_before_any_guide(self) -> None:
        self.refused("wrong_password", reading.guide_backup, "r1", FIRST, {"failure": "cluster", "password": "nope"})


class SecretNamesTest(unittest.TestCase):
    def test_names_that_say_they_hold_a_secret(self) -> None:
        for path, expected in (
            ("nodes/a/files/etc/ssh/ssh_host_ed25519_key", True),
            ("nodes/a/files/etc/ssh/ssh_host_ed25519_key.pub", False),
            ("nodes/a/files/root/.ssh/authorized_keys", False),
            ("nodes/a/files/etc/zfs/tank.key", True),
            ("nodes/a/files/etc/ceph/ceph.client.admin.keyring", True),
            ("nodes/a/files/etc/hosts", False),
            ("nodes/a/files/etc/apt/sources.list.d/pve.sources", False),
        ):
            with self.subTest(path=path):
                self.assertEqual(looks_secret(path), expected)

    def test_the_places_of_proxmox_ve_that_hold_secrets_whatever_their_names(self) -> None:
        provider = PveConfigProvider()
        for path, expected in (
            ("cluster/config.db", True),
            ("cluster/pve/priv/known_hosts", True),
            ("cluster/pve/nodes/pve-a/pve-ssl.key", True),
            ("cluster/pve/authkey.pub", False),
            ("cluster/corosync/authkey", True),
            ("cluster/corosync/corosync.conf", False),
            ("nodes/a/files/var/lib/iscsi/nodes/iqn.x/default", True),
            ("nodes/a/files/etc/postfix/sasl_passwd", True),
            ("nodes/a/files/etc/apt/auth.conf.d/pve.conf", True),
            ("nodes/a/files/etc/apt/sources.list.d/pve.sources", False),
            ("nodes/a/files/root/.ssh/id_ed25519", True),
            ("nodes/a/files/root/.ssh/id_ed25519.pub", False),
            ("cluster/pve/storage.cfg", False),
        ):
            with self.subTest(path=path):
                self.assertEqual(provider.secret(path), expected)


if __name__ == "__main__":
    unittest.main()
