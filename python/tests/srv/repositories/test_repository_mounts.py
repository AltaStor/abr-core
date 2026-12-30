# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core import broker_client, credential_encryption, mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    TASKS,
)
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import api_errors, repository_catalog, repository_mounts, session_lock, share_mount
from python.srv.services.api_errors import ApiError, api_error
from python.srv.services.engine import (
    point_records,
    point_storage,
    repository_admin,
    repository_checks,
    repository_records,
)
from python.srv.services.engine import repository_admin as engine_repository_admin
from python.srv.services.engine import repository_checks as engine_repository_checks

PASSWORD = "Nas-Secret,with=odd chars"
REAL_MOUNT_IN_BACKGROUND = repository_mounts.mount_in_background


class FakeMountsBroker:
    def __init__(self, root: Path, mountinfo: Path) -> None:
        self.root = root
        self.mountinfo = mountinfo
        self.mounts: dict[str, str] = {}
        self.calls: list[tuple[str, dict]] = []
        self.refuse: dict[str, broker_client.BrokerRefused | broker_client.BrokerUnavailable] = {}
        self.busy: set[str] = set()
        self.write()

    def write(self) -> None:
        lines = ["20 1 0:20 / / rw - ext4 /dev/sda1 rw", "21 20 0:21 / /run rw - tmpfs tmpfs rw"]
        lines += [f"{30 + index} 21 0:{30 + index} / {point} rw - cifs {source} rw" for index, (point, source) in enumerate(self.mounts.items())]
        self.mountinfo.write_text("\n".join(lines) + "\n")

    def point(self, arguments: dict) -> Path:
        return self.root / f"{arguments['repository_id']}{'.trial' if arguments.get('trial') else ''}"

    def __call__(self, socket_path, operation, arguments, *, timeout):
        self.calls.append((operation, dict(arguments)))
        key = operation + (".trial" if arguments.get("trial") else "")
        if key in self.refuse:
            raise self.refuse[key]
        point = self.point(arguments)
        if operation == "mount":
            source = "//" + "/".join([arguments["server"], arguments["share"], *([arguments["subfolder"]] if arguments.get("subfolder") else [])])
            point.mkdir(exist_ok=True)
            self.mounts[str(point)] = source
            self.write()
            return {"mount_point": str(point), "source": source, "already_mounted": False}
        if str(point) in self.busy:
            raise broker_client.BrokerRefused("busy", f"{point} is in use, so it is not unmounted")
        source = self.mounts.pop(str(point), None)
        self.write()
        if point.exists():
            shutil.rmtree(point)
        return {"mount_point": str(point), "unmounted": source is not None}

    def operations(self) -> list[str]:
        return [operation + (".trial" if arguments.get("trial") else "") for operation, arguments in self.calls]


class _MountsCase(unittest.TestCase):
    def setUp(self) -> None:
        for store in (REPOSITORIES, JOBS, TASKS, HYPERVISORS, BACKUPS):
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in (REPOSITORIES, JOBS, TASKS, HYPERVISORS, BACKUPS)])
        folder = tempfile.TemporaryDirectory(prefix="abr-repository-mounts-")
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        (base / "mounts").mkdir()
        self.broker = FakeMountsBroker(base / "mounts", base / "mountinfo")
        for handle in (
            patch.dict("os.environ", {credential_encryption.KEY_FILE_ENV: str(base / "credentials.key")}),
            patch.object(repository_mounts, "MOUNTS_ROOT", str(base / "mounts")),
            patch.object(share_mount, "MOUNTINFO", base / "mountinfo"),
            patch.object(repository_mounts.broker_client, "call", side_effect=self.broker),
            patch.object(repository_mounts, "mount_in_background"),
        ):
            handle.start()
            self.addCleanup(handle.stop)
        credential_encryption.reset_cipher()
        self.addCleanup(credential_encryption.reset_cipher)
        repository_mounts.STATE.clear()
        self.addCleanup(repository_mounts.STATE.clear)

    def add(self, **changes) -> dict:
        payload = {"name": "NAS", "type": "smb", "address": "\\\\nas.example\\backups\\vm", "username": "backup@corp.local", "password": PASSWORD}
        payload.update(changes)
        return engine_repository_admin.create_repository_record(payload)

    def refused(self, call) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call()
        return caught.exception

    def mount_arguments(self) -> list[dict]:
        return [arguments for operation, arguments in self.broker.calls if operation == "mount"]


class ShareCheckTests(_MountsCase):
    def check_share(self, **changes) -> dict:
        payload = {"type": "smb", "address": "\\\\nas.example\\backups\\vm", "username": "backup@corp.local", "password": PASSWORD}
        payload.update(changes)
        return engine_repository_checks.test_smb_connection(payload)

    def test_a_share_without_a_path_is_mounted_on_a_trial_point_checked_and_unmounted(self) -> None:
        result = self.check_share()

        self.assertEqual(result["status"], "success")
        self.assertIn("was mounted with this account, written to and unmounted again", result["message"])
        self.assertEqual(self.broker.operations(), ["mount.trial", "unmount.trial"])
        [arguments] = self.mount_arguments()
        self.assertEqual((arguments["server"], arguments["share"], arguments["subfolder"]), ("nas.example", "backups", "vm"))
        self.assertEqual(self.broker.mounts, {})
        self.assertEqual(REPOSITORIES, {})

    def test_a_share_that_does_not_mount_is_refused_as_the_create_call_refuses_it(self) -> None:
        self.broker.refuse["mount.trial"] = broker_client.BrokerRefused("refused", "mount error(13): Permission denied")
        self.broker.refuse["mount"] = broker_client.BrokerRefused("refused", "mount error(13): Permission denied")

        tested = self.refused(self.check_share)
        created = self.refused(self.add)

        self.assertEqual((tested.status_code, tested.code), (created.status_code, created.code))
        self.assertEqual(tested.code, "share_mount_failed")
        self.assertIn("mount error(13): Permission denied", tested.message)
        self.assertEqual(REPOSITORIES, {})

    def test_an_account_is_required_and_nothing_is_mounted_without_one(self) -> None:
        for changes in ({"username": None}, {"password": None}):
            with self.subTest(changes=changes):
                error = self.refused(lambda changes=changes: self.check_share(**changes))
                self.assertIn("needs username and password", error.message)
        self.assertEqual(self.broker.calls, [])

    def test_the_refusals_name_request_fields_not_cli_flags(self) -> None:
        messages = [
            self.refused(lambda: self.add(username=None, password=None)).message,
            self.refused(lambda: self.check_share(username=None)).message,
            self.refused(lambda: self.check_share(address="nas-only")).message,
            self.refused(lambda: self.add(name="NAS-2", address=None)).message,
        ]

        for message in messages:
            with self.subTest(message=message):
                self.assertNotIn("--", message)
        self.assertIn("needs username and password", messages[0])

    def test_the_trial_mount_is_unmounted_when_the_check_breaks(self) -> None:
        with patch.object(repository_checks, "_verify_local_repository", side_effect=RuntimeError("check broke")), self.assertRaises(RuntimeError):
            self.check_share()

        self.assertEqual(self.broker.operations(), ["mount.trial", "unmount.trial"])
        self.assertEqual(self.broker.mounts, {})


class CreateTests(_MountsCase):
    def test_a_share_without_a_path_is_mounted_by_the_server_at_its_own_point(self) -> None:
        created = self.add()

        [arguments] = self.mount_arguments()
        self.assertEqual(
            {key: value for key, value in arguments.items() if key != "repository_id"},
            {"server": "nas.example", "share": "backups", "subfolder": "vm", "username": "backup", "domain": "corp.local", "password": PASSWORD},
        )
        self.assertEqual(arguments["repository_id"], created["id"])
        self.assertEqual(created["path"], str(self.broker.root / created["id"]))
        self.assertEqual(created["status"], "available")
        self.assertTrue(REPOSITORIES[created["id"]]["metadata"]["managed_mount"])
        self.assertEqual(REPOSITORIES[created["id"]]["metadata"]["username"], "backup@corp.local")

    def test_an_account_is_required_and_nothing_is_mounted_without_one(self) -> None:
        for changes in ({"username": None}, {"password": None}):
            with self.subTest(changes=changes):
                error = self.refused(lambda changes=changes: self.add(**changes))
                self.assertIn("needs username and password", error.message)
        self.assertEqual(self.broker.calls, [])

    def test_a_bad_account_or_folder_is_refused_before_the_broker(self) -> None:
        for changes, words in (
            ({"username": "backup@корп"}, "no Cyrillic or other non-Latin characters"),
            ({"username": "Олег@corp"}, "no Cyrillic or other non-Latin characters"),
            ({"username": "backup@corp local"}, "may only hold Latin letters"),
            ({"username": "a@b@c"}, "more than one"),
            ({"address": "\\\\nas\\backups\\..\\etc"}, ". or .. parts"),
        ):
            with self.subTest(changes=changes):
                self.assertIn(words, self.refused(lambda changes=changes: self.add(**changes)).message)
        self.assertEqual(self.broker.calls, [])

    def test_a_host_account_the_repository_cannot_have_is_refused_before_the_broker(self) -> None:
        for changes, words in (
            ({"host_username": "backup@corp.local", "host_password": "x"}, "must differ from the repository's account"),
            ({"host_username": "CORP\\abr-hosts"}, "needs host_password with it"),
        ):
            with self.subTest(changes=changes):
                self.assertIn(words, self.refused(lambda changes=changes: self.add(**changes)).message)
        self.assertEqual(self.broker.calls, [])

    def test_a_share_with_a_host_account_keeps_it_for_the_hosts(self) -> None:
        checked = {"name": "session_lock", "status": "ok", "message": "locked", "sids": {"host": "S-1", "core": "S-2"}}
        with patch.object(session_lock, "check_share", return_value=checked) as probe:
            created = self.add(host_username="CORP\\abr-hosts", host_password="hosts")

        self.assertTrue(created["session_lock"]["enabled"])
        metadata = REPOSITORIES[created["id"]]["metadata"]
        self.assertEqual(metadata["host_username"], "CORP\\abr-hosts")
        self.assertEqual(self.mount_arguments()[0]["username"], "backup")
        self.assertEqual(probe.call_args.args[0]["path"], created["path"])
        self.assertEqual(metadata["lock_sids"]["host"], "S-1")

    def test_a_share_that_cannot_be_mounted_leaves_no_repository(self) -> None:
        self.broker.refuse["mount"] = broker_client.BrokerRefused("refused", "//nas.example/backups/vm could not be mounted: mount error 13 (Permission denied): the user name or password is wrong")

        error = self.refused(self.add)

        self.assertEqual((error.status_code, error.code), (422, "share_mount_failed"))
        self.assertIn("the user name or password is wrong", error.message)
        self.assertEqual(REPOSITORIES, {})

    def test_an_absent_broker_is_named(self) -> None:
        self.broker.refuse["mount"] = broker_client.BrokerUnavailable("nothing listens on /run/altastor-backup-mounts.sock")

        error = self.refused(self.add)

        self.assertEqual((error.status_code, error.code), (503, "mounts_broker_unavailable"))
        self.assertIn("systemctl status altastor-backup-mounts.socket", error.message)

    def test_a_busy_broker_is_named_busy_not_missing(self) -> None:
        self.broker.refuse["mount"] = broker_client.BrokerBusy("/run/altastor-backup-mounts.sock closed every connection unread for 15 s")

        error = self.refused(self.add)

        self.assertEqual((error.status_code, error.code), (503, "mounts_broker_unavailable"))
        self.assertIn("the mounts broker is busy", error.message)
        self.assertIn("Try again in a few seconds", error.message)
        self.assertNotIn("systemctl status", error.message)
        self.assertEqual(REPOSITORIES, {})

    def test_a_later_refusal_unmounts_what_was_mounted(self) -> None:
        with patch.object(repository_checks, "_assert_repository_is_usable", side_effect=api_errors.api_error(422, "x", "probe failed")):
            self.refused(self.add)

        self.assertEqual(self.broker.operations(), ["mount", "unmount"])
        self.assertEqual(self.broker.mounts, {})
        self.assertEqual(REPOSITORIES, {})

    def test_a_taken_name_is_refused_before_mounting(self) -> None:
        self.add()
        self.broker.calls.clear()

        self.assertEqual(self.refused(lambda: self.add(address="\\\\nas.example\\other")).code, "repository_name_exists")
        self.assertEqual(self.broker.calls, [])

    def test_without_a_credential_key_nothing_is_mounted(self) -> None:
        unusable = credential_encryption.CredentialKeyUnavailable("The credential key cannot be used")
        with patch.object(mongo_db_wrapper, "encrypt_secret", side_effect=unusable):
            error = self.refused(self.add)

        self.assertEqual((error.status_code, error.code), (503, "credential_key_unavailable"))
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(REPOSITORIES, {})

    def test_a_share_with_a_path_stays_mounted_by_hand(self) -> None:
        folder = self.broker.root.parent / "by-hand"
        folder.mkdir()

        with patch.object(repository_checks, "share_mount_check", return_value=None):
            created = self.add(path=str(folder))

        self.assertEqual(self.broker.calls, [])
        self.assertNotIn("managed_mount", REPOSITORIES[created["id"]]["metadata"])


class ShareSearchTests(_MountsCase):
    OTHER_ID = "5d3c1c52-6a53-4c0e-9f5e-0d7a5f0b7c11"
    SESSION = "job/vm/91b9bc07-b473-4759-832a-f0ca613d0b10"

    def setUp(self) -> None:
        super().setUp()
        self.marker: dict | None = None
        self.listing = self.enterContext(patch.object(repository_catalog, "list_repository_names", return_value=([], [])))
        self.enterContext(patch.object(repository_catalog, "disk_tool_lists_metadata", return_value=True))
        self.enterContext(patch.object(repository_catalog, "read_marker", side_effect=lambda repository: self.marker))
        self.enterContext(patch.object(repository_catalog, "_manifest_repository_ids", return_value=set()))
        self.marked = self.enterContext(patch.object(repository_catalog, "write_marker"))
        write = self.broker.write

        def write_with_files() -> None:
            write()
            for point in self.broker.mounts:
                (Path(point) / "photos").mkdir(exist_ok=True)

        self.broker.write = write_with_files

    def written_by(self, server_id: str) -> None:
        self.marker = {
            "repository_id": self.OTHER_ID, "repository_name": "NAS", "server_id": server_id, "server_name": "abr-2",
            "written_at": repository_catalog.utc_now(),
        }
        self.listing.return_value = ([f"{self.SESSION}/disk1"], [f"{self.SESSION}/manifest"])

    def search_warnings(self, created: dict) -> list[str]:
        return [warning for warning in created.get("warnings") or [] if "location" in warning]

    def test_a_share_with_other_files_is_searched_once(self) -> None:
        created = self.add()

        self.listing.assert_called_once()
        self.assertNotIn("found", created)
        self.assertEqual(self.search_warnings(created), [])
        self.marked.assert_called_once()

    def test_a_share_that_holds_backups_keeps_its_id_after_one_search(self) -> None:
        self.written_by(repository_catalog.server_identity.server_id())

        created = self.add()

        self.listing.assert_called_once()
        self.assertEqual(created["id"], self.OTHER_ID)
        self.assertEqual((created["found"]["sessions"], created["found"]["adopted"]), (1, True))
        self.assertEqual(self.broker.operations(), ["mount", "unmount", "mount"])
        self.assertEqual(list(self.broker.mounts), [str(self.broker.root / self.OTHER_ID)])

    def test_an_id_this_catalog_has_already_is_not_taken_again(self) -> None:
        self.written_by(repository_catalog.server_identity.server_id())
        REPOSITORIES[self.OTHER_ID] = {"id": self.OTHER_ID, "name": "old", "type": "local", "path": "/srv/old"}

        created = self.add()

        self.listing.assert_called_once()
        self.assertNotEqual(created["id"], self.OTHER_ID)
        self.assertEqual((created["found"]["sessions"], created["found"]["adopted"]), (1, False))
        self.assertEqual(self.broker.operations(), ["mount"])

    def test_a_share_another_server_uses_is_refused_unless_forced(self) -> None:
        self.written_by("another-server")

        self.assertEqual(self.refused(self.add).code, "repository_used_by_another_server")
        self.assertEqual((self.broker.mounts, REPOSITORIES), ({}, {}))
        self.listing.assert_called_once()

        self.listing.reset_mock()
        self.assertEqual(self.add(force=True)["id"], self.OTHER_ID)
        self.listing.assert_called_once()

    def test_a_search_that_was_cut_short_names_the_rebuild(self) -> None:
        self.listing.side_effect = StorageToolError("backup tool timed out after 600s")

        [warning] = self.search_warnings(self.add())

        self.assertIn("could not be read: backup tool timed out after 600s", warning)
        self.assertIn('abr repo rebuild --name "NAS" --dry-run', warning)
        self.listing.assert_called_once()

    def test_a_search_that_was_cut_short_still_knows_the_marker(self) -> None:
        self.written_by(repository_catalog.server_identity.server_id())
        self.listing.side_effect = StorageToolError("backup tool timed out after 600s")

        created = self.add()

        self.assertEqual(created["id"], self.OTHER_ID)
        [warning] = self.search_warnings(created)
        self.assertIn("could not be listed: backup tool timed out after 600s", warning)
        self.assertIn('abr repo rebuild --name "NAS" --dry-run', warning)

        self.written_by("another-server")
        REPOSITORIES.clear()
        self.assertEqual(self.refused(self.add).code, "repository_used_by_another_server")

    def test_a_folder_given_with_its_path_is_searched_once_too(self) -> None:
        folder = self.broker.root.parent / "by-hand"
        (folder / "photos").mkdir(parents=True)
        self.written_by(repository_catalog.server_identity.server_id())

        with patch.object(repository_checks, "share_mount_check", return_value=None):
            created = self.add(path=str(folder))

        self.listing.assert_called_once()
        self.assertEqual(created["id"], self.OTHER_ID)


class EditTests(_MountsCase):
    def setUp(self) -> None:
        super().setUp()
        self.repository = self.add()
        self.broker.calls.clear()

    def edit(self, **payload) -> dict:
        return engine_repository_admin.edit_repository_record(self.repository["id"], payload)

    def test_a_new_password_is_tried_on_its_own_point_before_the_swap(self) -> None:
        self.edit(password="New-Secret")

        self.assertEqual(self.broker.operations(), ["mount.trial", "unmount.trial", "unmount", "mount"])
        self.assertEqual(self.mount_arguments()[-1]["password"], "New-Secret")
        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["password"], "New-Secret")
        self.assertTrue(repository_mounts.is_mounted(REPOSITORIES[self.repository["id"]]))

    def test_a_wrong_new_password_leaves_the_repository_and_its_mount_alone(self) -> None:
        self.broker.refuse["mount.trial"] = broker_client.BrokerRefused("refused", "mount error 13 (Permission denied)")

        error = self.refused(lambda: self.edit(password="typo"))

        self.assertEqual(error.code, "share_mount_failed")
        self.assertEqual(self.broker.operations(), ["mount.trial"])
        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["password"], PASSWORD)
        self.assertTrue(repository_mounts.is_mounted(REPOSITORIES[self.repository["id"]]))

    def test_a_share_without_the_repositorys_backups_is_refused(self) -> None:
        point_dir = Path(self.repository["path"]) / "app-01" / "chain-1" / "task-1"
        BACKUPS["p1"] = point_records.normalize_backup_point(
            {
                "id": "p1", "repository_id": self.repository["id"], "vm_id": "vm-1", "vm_name": "app-01", "status": "available",
                "created_at": "2026-11-19T10:00:00+00:00", "execution_type": "ActiveFull",
                "artifact": {"disks": [{"index": 1, "abr_path": str(point_dir), "abr_backup_name": "01-disk.vmdk"}]},
            }
        )

        error = self.refused(lambda: self.edit(address="\\\\nas.example\\elsewhere"))

        self.assertEqual((error.status_code, error.code), (409, "repository_share_mismatch"))
        self.assertEqual(self.broker.operations(), ["mount.trial", "unmount.trial"])
        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["share"], "backups/vm")

    def test_a_trial_mount_that_cannot_be_unmounted_does_not_fail_the_edit_and_goes_with_the_next(self) -> None:
        self.broker.refuse["unmount.trial"] = broker_client.BrokerRefused("failed", "umount could not unmount it")
        self.edit(password="New-Secret")
        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["password"], "New-Secret")
        self.assertIn(f"{self.repository['path']}.trial", self.broker.mounts)

        self.broker.refuse.clear()
        self.broker.calls.clear()
        self.edit(password="Newer-Secret")

        self.assertEqual(self.broker.operations(), ["unmount.trial", "mount.trial", "unmount.trial", "unmount", "mount"])
        self.assertEqual(list(self.broker.mounts), [self.repository["path"]])

    def test_a_password_is_not_taken_untried_while_an_old_trial_mount_stays(self) -> None:
        self.broker.mounts[f"{self.repository['path']}.trial"] = "//nas.example/backups/vm"
        self.broker.write()
        self.broker.refuse["unmount.trial"] = broker_client.BrokerRefused("failed", "umount could not unmount it")

        self.refused(lambda: self.edit(password="typo"))

        self.assertEqual(self.broker.operations(), ["unmount.trial"])
        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["password"], PASSWORD)

    def test_a_share_that_holds_the_backups_is_taken(self) -> None:
        point_dir = Path(self.repository["path"]) / "app-01" / "chain-1" / "task-1"
        BACKUPS["p1"] = point_records.normalize_backup_point(
            {
                "id": "p1", "repository_id": self.repository["id"], "vm_id": "vm-1", "vm_name": "app-01", "status": "available",
                "created_at": "2026-11-19T10:00:00+00:00", "execution_type": "ActiveFull",
                "artifact": {"disks": [{"index": 1, "abr_path": str(point_dir), "abr_backup_name": "01-disk.vmdk"}]},
            }
        )
        original_call = self.broker.__call__

        def with_backups(socket_path, operation, arguments, *, timeout):
            reply = original_call(socket_path, operation, arguments, timeout=timeout)
            if operation == "mount" and arguments.get("trial"):
                (Path(reply["mount_point"]) / "app-01" / "chain-1" / "task-1").mkdir(parents=True)
            return reply

        with patch.object(repository_mounts.broker_client, "call", side_effect=with_backups):
            self.edit(address="\\\\192.168.1.20\\backups\\vm")

        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["server"], "192.168.1.20")

    def test_a_change_is_refused_while_sessions_use_the_repository(self) -> None:
        TASKS["t1"] = {"id": "t1", "status": "running", "task_type": "backup", "parameters": {"repository_id": self.repository["id"]}}

        error = self.refused(lambda: self.edit(password="New-Secret"))

        self.assertEqual(error.status_code, 409)
        self.assertEqual(self.broker.calls, [])

    def test_a_change_that_touches_no_mount_field_does_not_remount(self) -> None:
        self.edit(description="NAS in rack 2")

        self.assertEqual(self.broker.calls, [])

    def test_a_path_cannot_be_given_to_a_share_the_server_mounts(self) -> None:
        error = self.refused(lambda: self.edit(path="/mnt/elsewhere"))

        self.assertIn("takes no path", error.message)

    def test_a_share_in_use_is_not_swapped(self) -> None:
        self.broker.busy.add(self.repository["path"])

        error = self.refused(lambda: self.edit(password="New-Secret"))

        self.assertEqual(error.code, "repository_share_busy")
        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["password"], PASSWORD)


    def test_a_new_password_that_cannot_be_stored_is_refused_before_the_share_is_touched(self) -> None:
        unusable = credential_encryption.CredentialKeyUnavailable("The credential key cannot be used")
        with patch.object(mongo_db_wrapper, "encrypt_secret", side_effect=unusable):
            error = self.refused(lambda: self.edit(password="New-Secret"))

        self.assertEqual(error.code, "credential_key_unavailable")
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["password"], PASSWORD)
        self.assertTrue(repository_mounts.is_mounted(REPOSITORIES[self.repository["id"]]))

    def test_without_a_credential_key_an_edit_that_keeps_the_secret_is_saved(self) -> None:
        unusable = credential_encryption.CredentialKeyUnavailable("The credential key cannot be used")
        with patch.object(mongo_db_wrapper, "encrypt_secret", side_effect=unusable):
            self.edit(description="NAS in rack 2")

        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["description"], "NAS in rack 2")
        self.assertEqual(self.broker.calls, [])

    def test_an_edit_refused_after_the_swap_mounts_the_old_settings_again(self) -> None:
        refusal = api_error(503, "credential_key_unavailable", "The credential key cannot be used")
        with patch.object(repository_admin, "persist_repository", side_effect=refusal):
            error = self.refused(lambda: self.edit(password="New-Secret"))

        self.assertEqual(error.code, "credential_key_unavailable")
        self.assertEqual(self.broker.operations(), ["mount.trial", "unmount.trial", "unmount", "mount", "unmount", "mount"])
        self.assertEqual(self.mount_arguments()[-1]["password"], PASSWORD)
        self.assertEqual(REPOSITORIES[self.repository["id"]]["metadata"]["password"], PASSWORD)
        self.assertTrue(repository_mounts.is_mounted(REPOSITORIES[self.repository["id"]]))
        self.assertNotIn(self.repository["id"], repository_mounts.STATE)

    def test_a_check_that_refuses_the_new_share_leaves_the_old_one_mounted(self) -> None:
        refusal = api_error(422, "invalid_repository", "The Hyper-V host refused the account")
        with patch.object(repository_checks, "_assert_repository_is_usable", side_effect=refusal):
            self.refused(lambda: self.edit(address="\\\\192.168.1.20\\backups\\vm"))

        record = REPOSITORIES[self.repository["id"]]
        self.assertEqual(record["metadata"]["server"], "nas.example")
        self.assertEqual(repository_mounts.current_mount(record).source, "//nas.example/backups/vm")

    def test_old_settings_that_no_longer_mount_are_named_and_retried(self) -> None:
        original_call = self.broker.__call__
        mounts = []

        def old_password_rejected(socket_path, operation, arguments, *, timeout):
            if operation == "mount" and not arguments.get("trial"):
                mounts.append(arguments["password"])
                if arguments["password"] == PASSWORD:
                    raise broker_client.BrokerRefused("refused", "mount error 13 (Permission denied)")
            return original_call(socket_path, operation, arguments, timeout=timeout)

        refusal = api_error(503, "credential_key_unavailable", "The credential key cannot be used")
        with (
            patch.object(repository_mounts.broker_client, "call", side_effect=old_password_rejected),
            patch.object(repository_admin, "persist_repository", side_effect=refusal),
        ):
            error = self.refused(lambda: self.edit(password="New-Secret"))

        self.assertEqual(error.code, "credential_key_unavailable")
        self.assertEqual(mounts, ["New-Secret", PASSWORD])
        self.assertIn("Permission denied", repository_mounts.STATE[self.repository["id"]]["error"])
        repository_mounts.mount_in_background.assert_called_once()


class RemoveTests(_MountsCase):
    def test_removing_a_repository_unmounts_its_share(self) -> None:
        repository = self.add()

        engine_repository_admin.remove_repository_record(repository["id"])

        self.assertEqual(self.broker.mounts, {})
        self.assertNotIn(repository["id"], REPOSITORIES)

    def test_a_trial_mount_left_behind_goes_with_its_repository(self) -> None:
        repository = self.add()
        self.broker.mounts[f"{repository['path']}.trial"] = "//nas.example/backups/vm"
        self.broker.write()

        engine_repository_admin.remove_repository_record(repository["id"])

        self.assertEqual(self.broker.mounts, {})

    def test_a_share_in_use_keeps_its_repository(self) -> None:
        repository = self.add()
        self.broker.busy.add(repository["path"])

        error = self.refused(lambda: engine_repository_admin.remove_repository_record(repository["id"]))

        self.assertEqual((error.status_code, error.code), (409, "repository_share_busy"))
        self.assertIn(repository["id"], REPOSITORIES)


class StartupTests(_MountsCase):
    def setUp(self) -> None:
        super().setUp()
        self.repository = self.add()
        self.broker.calls.clear()

    def test_a_share_still_mounted_is_kept(self) -> None:
        repository_mounts.mount_all_once()

        self.assertEqual(self.broker.calls, [])

    def test_a_share_mounted_from_elsewhere_is_mounted_again(self) -> None:
        self.broker.mounts[self.repository["path"]] = "//old-nas/backups/vm"
        self.broker.write()

        repository_mounts.mount_all_once()

        self.assertEqual(self.broker.operations(), ["unmount", "mount"])
        self.assertEqual(self.broker.mounts[self.repository["path"]], "//nas.example/backups/vm")

    def test_a_missing_share_is_mounted_and_retried_with_growing_pauses(self) -> None:
        self.broker.mounts.clear()
        self.broker.write()
        self.broker.refuse["mount"] = broker_client.BrokerRefused("refused", "mount error 113 (No route to host): the server cannot be reached")
        pauses: list[int] = []

        def sleep(seconds: int) -> None:
            pauses.append(seconds)
            if len(pauses) == 3:
                self.broker.refuse.clear()

        repository_mounts._keep_mounting(sleep)

        self.assertEqual(pauses, [30, 60, 120])
        self.assertTrue(repository_mounts.is_mounted(REPOSITORIES[self.repository["id"]]))
        self.assertIsNone(repository_mounts.problem(self.repository["id"]))

    def test_until_then_the_repository_is_unavailable_with_the_reason(self) -> None:
        self.broker.mounts.clear()
        self.broker.write()
        self.broker.refuse["mount"] = broker_client.BrokerRefused("refused", "mount error 113 (No route to host): the server cannot be reached")
        repository_mounts.mount_all_once()

        listed = repository_records.normalize_repository_record(REPOSITORIES[self.repository["id"]])

        self.assertEqual(listed["status"], "unavailable")
        self.assertIn("The share " + chr(92) * 2 + "nas.example" + chr(92) + "backups" + chr(92) + "vm of repository NAS is not mounted at", listed["storage"]["error"])
        self.assertIn("the server cannot be reached", listed["storage"]["error"])
        self.assertIn("This server mounts it itself and keeps trying", listed["storage"]["error"])

    def test_a_password_this_server_cannot_read_is_named(self) -> None:
        self.broker.mounts.clear()
        self.broker.write()
        REPOSITORIES[self.repository["id"]]["metadata"]["password"] = credential_encryption.ENCRYPTED_PREFIX + "unreadable"

        failures = repository_mounts.mount_all_once()

        self.assertIn("cannot be decrypted with this server's credential key", failures[self.repository["id"]])
        self.assertEqual(self.broker.calls, [])


class AttemptInProgressTests(_MountsCase):
    def setUp(self) -> None:
        super().setUp()
        self.repository = self.add()
        self.broker.mounts.clear()
        self.broker.write()
        self.started = threading.Event()
        self.release = threading.Event()
        answer = self.broker

        def slow(socket_path, operation, arguments, *, timeout):
            if operation == "mount":
                self.started.set()
                self.release.wait(10)
                raise broker_client.BrokerRefused("refused", "mount error 115 (could not connect to nas.example): the server did not answer")
            return answer(socket_path, operation, arguments, timeout=timeout)

        handle = patch.object(repository_mounts.broker_client, "call", side_effect=slow)
        handle.start()
        self.addCleanup(handle.stop)

    def attempt(self) -> threading.Thread:
        outcome: list[BaseException | None] = []

        def run() -> None:
            try:
                repository_mounts.ensure_mounted(REPOSITORIES[self.repository["id"]])
                outcome.append(None)
            except BaseException as exc:
                outcome.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(lambda: self.assertIsInstance(outcome[0] if outcome else None, ApiError))
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.release.set)
        self.assertTrue(self.started.wait(5))
        return thread

    def test_reading_the_repository_does_not_wait_for_a_mount_attempt(self) -> None:
        thread = self.attempt()
        started = time.monotonic()

        listed = repository_records.normalize_repository_record(REPOSITORIES[self.repository["id"]])

        self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(thread.is_alive())
        self.assertEqual(listed["status"], "unavailable")
        self.assertIn("nothing is mounted there, and an attempt to mount it is in progress", listed["storage"]["error"])
        self.release.set()
        thread.join(5)

    def test_the_last_reason_stays_shown_while_the_next_attempt_runs_and_the_flag_goes_when_it_ends(self) -> None:
        self.release.set()
        self.attempt().join(5)
        self.release.clear()
        self.started.clear()
        thread = self.attempt()

        error = repository_records.normalize_repository_record(REPOSITORIES[self.repository["id"]])["storage"]["error"]

        self.assertIn(
            "nothing is mounted there, and an attempt to mount it is in progress; the last attempt to mount it said: The share "
            "of repository NAS could not be mounted: mount error 115",
            error,
        )
        self.release.set()
        thread.join(5)
        self.assertFalse(repository_mounts.attempt_running(self.repository["id"]))
        error = repository_records.normalize_repository_record(REPOSITORIES[self.repository["id"]])["storage"]["error"]
        self.assertNotIn("in progress", error)
        self.assertIn("mount error 115", error)

    def test_the_state_of_another_repository_is_recorded_and_read_while_a_mount_attempt_runs(self) -> None:
        thread = self.attempt()
        started = time.monotonic()

        repository_mounts._note("other", "refused")

        self.assertEqual(repository_mounts.problem("other"), "refused")
        self.assertLess(time.monotonic() - started, 2)
        self.release.set()
        thread.join(5)

    def test_reading_the_job_definitions_is_refused_at_once_while_a_mount_attempt_runs(self) -> None:
        thread = self.attempt()
        started = time.monotonic()

        with self.assertRaises(ApiError) as refused:
            repository_catalog.show_job_definitions(self.repository["id"])

        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual((refused.exception.status_code, refused.exception.code), (409, "repository_share_not_mounted"))
        self.assertIn("an attempt to mount it is in progress", refused.exception.message)
        self.release.set()
        thread.join(5)


class RetryAfterOutageTests(_MountsCase):
    def test_a_failed_mount_on_demand_starts_the_retries_once(self) -> None:
        repository = self.add()
        self.broker.mounts.clear()
        self.broker.write()
        self.broker.refuse["mount"] = broker_client.BrokerRefused("refused", "mount error 113 (No route to host)")

        with patch.object(repository_mounts, "mount_in_background") as retries:
            for _ in range(2):
                with self.assertRaises(ApiError):
                    repository_mounts.ensure_mounted(REPOSITORIES[repository["id"]])

        self.assertEqual(retries.call_count, 2)

    def test_only_one_retrier_runs_at_a_time(self) -> None:
        release = threading.Event()

        with patch.object(repository_mounts, "_keep_mounting", side_effect=lambda: release.wait(5)):
            first = REAL_MOUNT_IN_BACKGROUND()
            second = REAL_MOUNT_IN_BACKGROUND()
            release.set()
            first.join(5)

        self.assertIs(first, second)
        self.assertNotIn("thread", repository_mounts.RETRIER)

    def test_a_share_in_use_starts_no_retries(self) -> None:
        repository = self.add()
        self.broker.mounts[repository["path"]] = "//old/share"
        self.broker.write()
        self.broker.busy.add(repository["path"])

        with patch.object(repository_mounts, "mount_in_background") as retries, self.assertRaises(ApiError):
            repository_mounts.ensure_mounted(REPOSITORIES[repository["id"]])

        retries.assert_not_called()


class EnsureMountedTests(_MountsCase):
    def test_a_session_mounts_a_share_that_went_away(self) -> None:
        repository = self.add()
        self.broker.mounts.clear()
        self.broker.write()

        share_mount.ensure_share_mounted(REPOSITORIES[repository["id"]])

        self.assertTrue(repository_mounts.is_mounted(REPOSITORIES[repository["id"]]))

    def test_a_share_that_cannot_be_mounted_stops_the_session_with_the_reason(self) -> None:
        repository = self.add()
        self.broker.mounts.clear()
        self.broker.write()
        self.broker.refuse["mount"] = broker_client.BrokerRefused("refused", "mount error 112 (Host is down): the server is down")

        with self.assertRaises(share_mount.ShareNotMountedError) as caught:
            share_mount.ensure_share_mounted(REPOSITORIES[repository["id"]])
        self.assertIn("the server is down", str(caught.exception))

    def test_an_api_check_mounts_it_too(self) -> None:
        repository = self.add()
        self.broker.mounts.clear()
        self.broker.write()

        point_storage._ensure_share_mounted(REPOSITORIES[repository["id"]])

        self.assertTrue(repository_mounts.is_mounted(REPOSITORIES[repository["id"]]))


    def test_a_repository_check_mounts_a_share_that_went_away(self) -> None:
        repository = self.add()
        self.broker.mounts.clear()
        self.broker.write()
        shutil.rmtree(repository["path"])

        result = engine_repository_admin.verify_repository(repository["id"])

        self.assertNotIn("Path does not exist", str(result.get("message")))
        self.assertTrue(repository_mounts.is_mounted(REPOSITORIES[repository["id"]]))

    def test_a_repository_check_names_why_the_share_cannot_be_mounted(self) -> None:
        repository = self.add()
        self.broker.mounts.clear()
        self.broker.write()
        shutil.rmtree(repository["path"])
        self.broker.refuse["mount"] = broker_client.BrokerRefused("refused", "mount error 112 (Host is down): the server is down")

        result = engine_repository_admin.verify_repository(repository["id"])

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["checks"], [{"name": "mounted", "status": "failed"}])
        self.assertIn("the server is down", result["message"])


class LostServerTests(unittest.TestCase):
    def test_only_an_smb_repository_whose_server_does_not_answer_is_called_lost(self) -> None:
        smb = {"id": "r1", "name": "nas", "type": "smb", "path": "/run/altastor-backup-mounts/r1", "metadata": {"server": "nas.example"}}
        with patch.object(repository_mounts, "server_answers", return_value=False):
            self.assertIn("stopped answering", repository_mounts.share_lost_message(smb) or "")
            self.assertIsNone(repository_mounts.share_lost_message({"type": "local", "path": "/srv"}))
            self.assertIsNone(repository_mounts.share_lost_message({"type": "smb", "metadata": {}}))
        with patch.object(repository_mounts, "server_answers", return_value=True):
            self.assertIsNone(repository_mounts.share_lost_message(smb))

    def test_a_synthetic_full_names_the_lost_server_too(self) -> None:
        from python.srv.services import synthetic_full

        smb = {"id": "r1", "name": "nas", "type": "smb", "path": "/run/altastor-backup-mounts/r1", "metadata": {"server": "nas.example"}}
        with patch.object(repository_mounts, "server_answers", return_value=False):
            self.assertIn("stopped answering", synthetic_full._out_of_space_message(smb, 0))
            self.assertIn("stopped answering", synthetic_full._no_room_detail(smb, [], None) or "")

    def test_the_server_is_asked_on_445_then_139(self) -> None:
        tried = []

        def connect(address, timeout):
            tried.append(address[1])
            raise OSError("refused")

        with patch.object(repository_mounts.socket, "create_connection", side_effect=connect):
            self.assertFalse(repository_mounts.server_answers("nas.example"))
        self.assertEqual(tried, [445, 139])


if __name__ == "__main__":
    unittest.main()
