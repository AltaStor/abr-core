# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES
from python.srv.core.share_accounts import hosts_account
from python.srv.core.storage_tool import SECRET_MASK
from python.srv.plugins.hyperv import hyperv
from python.srv.services import session_lock
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import repository_admin, repository_checks
from python.srv.services.engine import repository_checks as engine_repository_checks
from python.srv.services.session_lock import protection_view, same_account

SHARE = {"server": "nas.example.test", "share": "AbrBackups", "username": "CORP\\abr-core", "password": "core-secret"}
HOST = {"host_username": "CORP\\abr-hosts", "host_password": "host-secret"}
SIDS = {"host": "S-1-5-21-1-2-3-1009", "core": "S-1-5-21-1-2-3-1008"}


def passed_probe(record: dict) -> dict | None:
    """The repository check of a share that holds locked sessions, as session_lock.check_share reports it."""
    if not session_lock.in_lock_mode(record):
        return None
    return {"name": "session_lock", "status": "ok", "message": "A probe session was locked", "sids": dict(SIDS)}


class SameAccountTests(unittest.TestCase):
    def test_names_that_may_be_one_account_are_the_same(self) -> None:
        for first, second in (
            ("CORP\\abr", "corp\\ABR"),
            ("abr", "CORP\\abr"),
            ("CORP\\abr", "abr@corp.example.com"),
            ("abr@corp.example.com", "abr@CORP.example.com"),
        ):
            with self.subTest(first=first, second=second):
                self.assertTrue(same_account(first, second))

    def test_other_users_or_other_domains_are_different_accounts(self) -> None:
        for first, second in (
            ("CORP\\abr-core", "CORP\\abr-hosts"),
            ("CORP\\abr", "LAB\\abr"),
            ("abr@corp.example.com", "abr@lab.example.com"),
        ):
            with self.subTest(first=first, second=second):
                self.assertFalse(same_account(first, second))


class _SmbRepositoryCase(unittest.TestCase):
    def setUp(self) -> None:
        REPOSITORIES.clear()
        self.addCleanup(REPOSITORIES.clear)
        root = tempfile.mkdtemp(prefix="abr-host-account-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.path = Path(root) / "smb"
        self.path.mkdir(mode=0o750)
        for target, value in (
            ("share_mount_check", {"name": "share_mount", "status": "ok", "message": "mounted"}),
        ):
            handle = patch.object(repository_checks, target, return_value=value)
            handle.start()
            self.addCleanup(handle.stop)
        account = patch.object(
            hyperv, "check_share_account", return_value={"name": "share_account", "status": "ok", "message": "opened"}
        )
        self.check = account.start()
        self.addCleanup(account.stop)
        probe = patch.object(session_lock, "check_share", side_effect=lambda record: passed_probe(record))
        self.probe = probe.start()
        self.addCleanup(probe.stop)

    def create(self, **fields: object) -> dict:
        payload = {"name": "NAS", "type": "smb", "path": str(self.path), **SHARE, **fields}
        return repository_admin.create_repository_record(payload)

    def refused(self, call, *args) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call(*args)
        self.assertEqual(caught.exception.status_code, 422)
        return caught.exception

    def metadata(self, repository: dict) -> dict:
        return REPOSITORIES[repository["id"]]["metadata"]


class CreateTests(_SmbRepositoryCase):
    def test_a_repository_with_a_host_account_locks_its_sessions_and_never_shows_the_password(self) -> None:
        created = self.create(**HOST)

        self.assertEqual(created["host_username"], "CORP\\abr-hosts")
        self.assertEqual(created["metadata"]["host_password"], SECRET_MASK)
        self.assertEqual(created["metadata"]["password"], SECRET_MASK)
        self.assertTrue(created["session_lock"]["enabled"])
        self.assertEqual(created["session_lock"]["hosts_account"], "CORP\\abr-hosts")
        self.assertEqual(self.metadata(created)["host_password"], "host-secret")

    def test_a_repository_with_one_account_says_its_sessions_are_open_to_the_hosts(self) -> None:
        created = self.create()

        self.assertNotIn("host_username", created)
        self.assertFalse(created["session_lock"]["enabled"])
        self.assertEqual(created["session_lock"]["hosts_account"], "CORP\\abr-core")
        self.assertIn("abr repo edit --host-user --host-password", created["session_lock"]["message"])

    def test_the_host_account_must_differ_from_the_repository_account(self) -> None:
        for name in ("CORP\\abr-core", "abr-core", "abr-core@corp.example.com"):
            with self.subTest(name=name):
                error = self.refused(lambda: self.create(host_username=name, host_password="x"))
                self.assertIn("must differ from the repository's account CORP\\abr-core", error.message)
        self.assertEqual(REPOSITORIES, {})

    def test_a_host_account_needs_its_password(self) -> None:
        error = self.refused(lambda: self.create(host_username="CORP\\abr-hosts"))

        self.assertIn("The host account CORP\\abr-hosts needs host_password with it", error.message)

    def test_a_host_password_needs_its_account(self) -> None:
        error = self.refused(lambda: self.create(host_password="x"))

        self.assertIn("A host password needs its host account", error.message)

    def test_a_host_account_needs_the_repository_account(self) -> None:
        payload = {"name": "NAS", "type": "smb", "path": str(self.path), "server": "nas", "share": "s", **HOST}

        error = self.refused(repository_admin.create_repository_record, payload)

        self.assertIn("A host account needs the repository's own account", error.message)

    def test_a_host_account_the_nodes_could_not_take_is_refused(self) -> None:
        error = self.refused(lambda: self.create(host_username="CORP\\abr\\hosts", host_password="x"))

        self.assertIn("holds more than one \\ or @", error.message)

    def test_only_an_smb_repository_has_a_host_account(self) -> None:
        payload = {"name": "Local", "type": "local", "path": str(self.path), **HOST}

        error = self.refused(repository_admin.create_repository_record, payload)

        self.assertIn("Only an SMB repository has a host account", error.message)


class EditTests(_SmbRepositoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.repository = self.create()
        self.check.reset_mock()

    def edit(self, payload: dict) -> dict:
        return repository_admin.edit_repository_record(self.repository["id"], payload)

    def test_a_host_account_given_later_turns_the_lock_on_and_is_checked_from_a_host(self) -> None:
        edited = self.edit(dict(HOST))

        self.assertTrue(edited["session_lock"]["enabled"])
        self.check.assert_called_once()
        self.assertEqual(self.check.call_args.args[0]["metadata"]["host_username"], "CORP\\abr-hosts")

    def test_the_sessions_held_already_are_locked_when_the_lock_turns_on(self) -> None:
        with patch.object(session_lock, "request_lock_pass") as requested:
            self.edit(dict(HOST))
            self.edit({"host_password": "renewed"})

        requested.assert_called_once_with()

    def test_a_new_host_password_alone_is_kept_with_the_account(self) -> None:
        self.edit(dict(HOST))

        self.edit({"host_password": "renewed"})

        self.assertEqual(self.metadata(self.repository)["host_username"], "CORP\\abr-hosts")
        self.assertEqual(self.metadata(self.repository)["host_password"], "renewed")

    def test_another_host_account_needs_its_own_password(self) -> None:
        self.edit(dict(HOST))

        error = self.refused(self.edit, {"host_username": "CORP\\other-hosts"})

        self.assertIn("the password of CORP\\abr-hosts is not used for another account", error.message)
        self.assertEqual(self.metadata(self.repository)["host_username"], "CORP\\abr-hosts")

    def test_an_empty_host_account_removes_it_and_its_password(self) -> None:
        self.edit(dict(HOST))

        edited = self.edit({"host_username": ""})

        self.assertFalse(edited["session_lock"]["enabled"])
        self.assertIsNone(self.metadata(self.repository)["host_username"])
        self.assertIsNone(self.metadata(self.repository)["host_password"])

    def locked_points(self) -> dict:
        locked = {"state": "locked", "locked_at": "2026-12-09T10:00:00+00:00", "items": 7, "seconds": 1.1}
        BACKUPS.clear()
        self.addCleanup(BACKUPS.clear)
        BACKUPS["p-1"] = {"id": "p-1", "repository_id": self.repository["id"], "session_lock": dict(locked)}
        BACKUPS["p-2"] = {"id": "p-2", "repository_id": self.repository["id"], "session_lock": {"state": "failed", "error": "x"}}
        BACKUPS["p-other"] = {"id": "p-other", "repository_id": "elsewhere", "session_lock": dict(locked)}
        return locked

    def test_removing_the_host_account_forgets_that_the_sessions_were_locked(self) -> None:
        self.edit(dict(HOST))
        locked = self.locked_points()

        with patch.object(session_lock, "request_lock_pass") as requested:
            self.edit({"host_username": ""})

        self.assertIsNone(BACKUPS["p-1"]["session_lock"])
        self.assertIsNone(BACKUPS["p-2"]["session_lock"])
        self.assertEqual(BACKUPS["p-other"]["session_lock"], locked)
        requested.assert_not_called()

    def test_another_host_account_locks_every_session_again_for_itself(self) -> None:
        self.edit(dict(HOST))
        self.locked_points()

        with patch.object(session_lock, "request_lock_pass") as requested:
            self.edit({"host_username": "CORP\\other-hosts", "host_password": "other"})

        self.assertIsNone(BACKUPS["p-1"]["session_lock"])
        requested.assert_called_once_with()

    def test_a_new_host_password_keeps_the_lock_states(self) -> None:
        self.edit(dict(HOST))
        locked = self.locked_points()

        self.edit({"host_password": "renewed"})

        self.assertEqual(BACKUPS["p-1"]["session_lock"], locked)

    def test_removing_a_host_account_there_is_not_is_no_edit(self) -> None:
        error = self.refused(self.edit, {"host_username": ""})

        self.assertIn("requires at least one editable option", error.message)

    def test_the_repository_account_cannot_be_removed_under_a_host_account(self) -> None:
        self.edit(dict(HOST))

        error = self.refused(self.edit, {"username": ""})

        self.assertIn("A host account needs the repository's own account", error.message)

    def test_the_repository_account_cannot_become_the_host_account(self) -> None:
        self.edit(dict(HOST))

        error = self.refused(self.edit, {"username": "CORP\\abr-hosts", "password": "x"})

        self.assertIn("must differ", error.message)

    def test_a_description_edit_keeps_the_host_account_and_asks_no_host(self) -> None:
        self.edit(dict(HOST))
        self.check.reset_mock()

        self.edit({"description": "edited"})

        self.check.assert_not_called()
        self.assertEqual(self.metadata(self.repository)["host_password"], "host-secret")


class RepositoryCheckTests(_SmbRepositoryCase):
    def failing(self, message: str) -> None:
        failed = {"name": "session_lock", "status": "failed", "message": f"Backup sessions cannot be locked: {message}"}
        self.probe.side_effect = lambda record: failed if session_lock.in_lock_mode(record) else None

    def test_a_host_account_is_taken_once_the_share_proved_it_can_lock_and_the_sids_are_kept(self) -> None:
        created = self.create(**HOST)

        checked = self.probe.call_args.args[0]
        self.assertEqual(checked["metadata"]["host_username"], "CORP\\abr-hosts")
        self.assertEqual(self.metadata(created)["lock_sids"], {
            "host_account": "CORP\\abr-hosts",
            "host": SIDS["host"],
            "core_account": "CORP\\abr-core",
            "core": SIDS["core"],
        })

    def test_a_share_that_cannot_lock_refuses_the_host_account_and_keeps_nothing(self) -> None:
        self.failing("the host account CORP\\abr-hosts may change the permissions of the files it writes")

        error = self.refused(lambda: self.create(**HOST))

        self.assertIn("may change the permissions of the files it writes", error.message)
        self.assertEqual(REPOSITORIES, {})

    def test_a_repository_with_one_account_keeps_no_sids(self) -> None:
        created = self.create()

        self.assertNotIn("lock_sids", self.metadata(created))

    def test_a_probe_left_on_the_share_is_a_warning(self) -> None:
        left = {"name": "session_lock", "status": "warning", "message": "remove it by hand", "sids": dict(SIDS)}
        self.probe.side_effect = lambda record: left

        created = self.create(**HOST)

        self.assertIn("remove it by hand", created["warnings"])
        self.assertEqual(self.metadata(created)["lock_sids"]["host"], SIDS["host"])

    def test_an_edit_that_cannot_lock_leaves_the_repository_as_it_was(self) -> None:
        repository = self.create()
        self.failing("the host account CORP\\abr-hosts can write into the repository's folder")

        error = self.refused(repository_admin.edit_repository_record, repository["id"], dict(HOST))

        self.assertIn("can write into the repository's folder", error.message)
        self.assertIsNone(self.metadata(repository).get("host_username"))

    def test_removing_the_host_account_forgets_its_sids(self) -> None:
        repository = self.create(**HOST)

        repository_admin.edit_repository_record(repository["id"], {"host_username": ""})

        self.assertNotIn("lock_sids", self.metadata(repository))

    def test_verify_probes_the_share_again_and_keeps_the_sids_it_found(self) -> None:
        repository = self.create(**HOST)
        self.probe.reset_mock()
        renewed = {"host": "S-1-5-21-9", "core": "S-1-5-21-8"}
        self.probe.side_effect = lambda record: {**passed_probe(record), "sids": renewed}

        verified = repository_admin.verify_repository(repository["id"])

        self.probe.assert_called_once()
        self.assertEqual(verified["status"], "success")
        self.assertNotIn("lock_sids", verified)
        self.assertEqual(self.metadata(repository)["lock_sids"]["host"], "S-1-5-21-9")

    def test_verify_fails_on_a_share_that_no_longer_locks(self) -> None:
        repository = self.create(**HOST)
        self.failing("a session cannot be locked on \\\\nas.example.test\\AbrBackups")

        verified = repository_admin.verify_repository(repository["id"])

        self.assertEqual(verified["status"], "error")
        self.assertIn("a session cannot be locked", verified["message"])
        self.assertEqual(REPOSITORIES[repository["id"]]["last_verify"]["status"], "error")
        self.assertEqual(self.metadata(repository)["lock_sids"]["host"], SIDS["host"])

    def test_the_connection_test_probes_with_the_host_account_and_keeps_nothing(self) -> None:
        payload = {"type": "smb", "path": str(self.path), **SHARE, **HOST}

        with patch.object(repository_checks, "_ensure_smb_repository_share"):
            result = engine_repository_checks.test_smb_connection(payload)

        self.assertEqual(result["status"], "success")
        self.assertEqual(self.probe.call_args.args[0]["metadata"]["host_username"], "CORP\\abr-hosts")
        self.assertNotIn("lock_sids", result)
        self.assertEqual(REPOSITORIES, {})


class HostsAccountTests(unittest.TestCase):
    def test_the_hosts_get_the_host_account_in_lock_mode_and_the_one_account_otherwise(self) -> None:
        locked = {"type": "smb", "metadata": {**SHARE, **HOST}}
        open_to_hosts = {"type": "smb", "metadata": dict(SHARE)}

        self.assertEqual(hosts_account(locked), ("CORP\\abr-hosts", "host-secret"))
        self.assertEqual(hosts_account(open_to_hosts), ("CORP\\abr-core", "core-secret"))

    def test_a_share_this_server_makes_has_no_host_account_and_says_so(self) -> None:
        own = {"type": "smb", "metadata": {"support_hyperv": True, "share": "abr-1$", "username": "abr-smb-1"}}

        view = protection_view(own)

        self.assertEqual((view["enabled"], view["hosts_account"]), (False, "abr-smb-1"))
        self.assertIsNone(protection_view({"type": "s3", "metadata": {}}))

    def test_a_repository_without_an_account_says_the_hosts_cannot_use_it(self) -> None:
        view = protection_view({"type": "smb", "metadata": {"server": "nas", "share": "s"}})

        self.assertIn("Hyper-V and Proxmox VE jobs cannot use the repository", view["message"])


if __name__ == "__main__":
    unittest.main()
