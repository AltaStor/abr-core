# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import json
import logging
import os
import pwd
import socket
import stat
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from python.srv.brokers import broker_core, shares_broker
from python.srv.core import broker_client, credential_encryption, mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    TASKS,
)
from python.srv.plugins.hyperv import vhdx_tool
from python.srv.services import (
    posix_acl,
    rbac,
    repository_shares,
    session_lock,
    share_mount,
)
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import repository_admin, repository_records
from python.tests.srv.brokers.fake_samba import SMB_CONF_TEXT, current_user, make_system, open_above
from python.tests.srv.rbac.rbac_case import RbacApiCase

SHARE_NAME = r"^abr-[a-z0-9]{8}\$$"
USER_NAME = r"^abr-smb-[a-z0-9]{8}$"


class _Broker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.error: Exception | None = None
        self.extra: dict[str, dict] = {}

    def __call__(self, socket_path, operation, arguments, *, timeout):
        self.calls.append((operation, dict(arguments)))
        if self.error is not None:
            raise self.error
        return {"share": arguments.get("share"), "user": arguments.get("user"), **self.extra.get(operation, {})}


class _Catalog(unittest.TestCase):
    def setUp(self) -> None:
        for store in (REPOSITORIES, JOBS, TASKS, HYPERVISORS):
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in (REPOSITORIES, JOBS, TASKS, HYPERVISORS)])
        folder = tempfile.TemporaryDirectory(prefix="abr-repository-shares-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        environment = patch.dict(
            "os.environ",
            {credential_encryption.KEY_FILE_ENV: str(self.root / "credentials.key"), repository_shares.SHARES_CONF_ENV: str(self.root / "no-shares.conf")},
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.smb_conf = self.root / "smb.conf"
        self.smb_conf.write_text(f"[global]\n   workgroup = WORKGROUP\ninclude = {self.root / 'no-shares.conf'}\ninclude = {self.root / 'samba-shares.conf'}\n")
        smb_conf = patch.object(repository_shares, "SMB_CONF", self.smb_conf)
        smb_conf.start()
        self.addCleanup(smb_conf.stop)
        credential_encryption.reset_cipher()
        self.addCleanup(credential_encryption.reset_cipher)
        repository_shares._SERVER_CACHE.clear()
        self.addCleanup(repository_shares._SERVER_CACHE.clear)
        self.folder = self.root / "repo1"
        self.folder.mkdir()
        self.repository = repository_admin.create_repository_record({"name": "Local-Repo-1", "type": "local", "path": str(self.folder)})
        HYPERVISORS["hv"] = {"id": "hv", "name": "Hyper-V", "kind": "hyperv", "type": "hyper-v"}
        HYPERVISORS["vc"] = {"id": "vc", "name": "vCenter", "kind": "vcenter", "type": "vsphere"}

    def stored(self) -> dict:
        return REPOSITORIES[self.repository["id"]]

    def refused(self, call) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call()
        return caught.exception

    def serve(self) -> None:
        metadata = self.stored()["metadata"]
        Path(os.environ[repository_shares.SHARES_CONF_ENV]).write_text(f"[{metadata['share']}]\n    path = {os.path.realpath(self.folder)}\n    valid users = {metadata['username']}\n")

    def lose_include(self) -> None:
        self.smb_conf.write_text("[global]\n   workgroup = WORKGROUP\n")


class _SharesCase(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self.broker = _Broker()
        call = patch.object(repository_shares.broker_client, "call", side_effect=self.broker)
        call.start()
        self.addCleanup(call.stop)

    def share(self) -> dict:
        return repository_shares.share_repository(self.stored())

    def unshare(self) -> dict:
        return repository_shares.unshare_repository(self.stored())


class AccountLeftTests(_SharesCase):
    def test_a_share_whose_account_is_left_is_still_unshared_and_the_account_is_named(self) -> None:
        self.share()
        self.broker.extra["remove-share"] = {"removed_share": True, "removed_account": False, "account_error": "the Samba account abr-smb-x could not be removed (pdbedit: locked)"}

        with self.assertLogs(repository_shares.logger, "WARNING") as logs:
            unshared = self.unshare()

        self.assertFalse(repository_shares.is_shared(unshared))
        self.assertIn("could not be removed (pdbedit: locked)", "\n".join(logs.output))


class ShareTests(_SharesCase):
    def test_a_local_repository_is_shared_with_generated_names_and_an_encrypted_password(self) -> None:
        shared = self.share()

        [(operation, arguments)] = self.broker.calls
        self.assertEqual(operation, "add-share")
        self.assertRegex(arguments["share"], SHARE_NAME)
        self.assertRegex(arguments["user"], USER_NAME)
        self.assertRegex(arguments["password"], r"^[A-Za-z0-9]{40}$")
        self.assertEqual(arguments["path"], os.path.realpath(self.folder))
        metadata = self.stored()["metadata"]
        self.assertEqual((self.stored()["type"], metadata["support_hyperv"]), ("smb", True))
        self.assertEqual((metadata["share"], metadata["username"]), (arguments["share"], arguments["user"]))
        self.assertEqual(metadata["password"], arguments["password"])
        stored = mongo_db_wrapper._repository_for_storage(self.stored(), None)["metadata"]["password"]
        self.assertTrue(credential_encryption.is_encrypted(stored))
        self.assertEqual(credential_encryption.decrypt_secret(stored), arguments["password"])
        self.assertEqual(repository_shares.network_path(shared), f"\\\\{metadata['server']}\\{arguments['share']}")

    def test_a_shared_repository_is_not_shared_again(self) -> None:
        self.share()

        self.share()

        self.assertEqual([operation for operation, _ in self.broker.calls], ["add-share"])

    def test_a_repository_that_is_not_local_is_refused(self) -> None:
        REPOSITORIES[self.repository["id"]] = {**self.stored(), "type": "s3"}

        error = self.refused(self.share)

        self.assertEqual((error.status_code, error.code), (409, "repository_not_local"))
        self.assertEqual(self.broker.calls, [])

    def test_without_a_credential_key_nothing_is_created(self) -> None:
        with patch.object(repository_shares, "credential_key_problem", return_value="The credential key cannot be read"):
            error = self.refused(self.share)

        self.assertEqual(error.code, "credential_key_unavailable")
        self.assertEqual(self.broker.calls, [])

    def test_a_share_the_catalog_cannot_record_is_removed_again(self) -> None:
        with patch.object(repository_shares, "persist_repository", side_effect=RuntimeError("catalog down")), self.assertRaises(RuntimeError):
            self.share()

        self.assertEqual([operation for operation, _ in self.broker.calls], ["add-share", "remove-share"])
        self.assertEqual(self.broker.calls[1][1], {"share": self.broker.calls[0][1]["share"], "user": self.broker.calls[0][1]["user"]})
        self.assertEqual(self.stored()["type"], "local")

    def test_the_password_is_never_logged(self) -> None:
        with self.assertLogs("python.srv", level=logging.DEBUG) as logs:
            self.share()
            self.unshare()

        password = self.broker.calls[0][1]["password"]
        self.assertTrue(logs.output)
        self.assertFalse(any(password in line for line in logs.output))


class LeftBehindShareTests(_SharesCase):
    def setUp(self) -> None:
        super().setUp()
        self.conf = self.root / "samba-shares.conf"
        environment = patch.dict("os.environ", {repository_shares.SHARES_CONF_ENV: str(self.conf)})
        environment.start()
        self.addCleanup(environment.stop)

    def configure(self, share: str, user: str, path: str) -> None:
        with self.conf.open("a") as handle:
            handle.write(f"[{share}]\n    path = {path}\n    valid users = {user}\n\n")

    def test_a_share_left_behind_on_the_same_folder_is_removed_before_the_new_one(self) -> None:
        self.configure("abr-orphan01$", "abr-smb-orphan01", os.path.realpath(self.folder))

        self.share()

        self.assertEqual([operation for operation, _ in self.broker.calls], ["remove-share", "add-share"])
        self.assertEqual(self.broker.calls[0][1], {"share": "abr-orphan01$", "user": "abr-smb-orphan01"})
        self.assertTrue(repository_shares.is_shared(self.stored()))

    def test_shares_of_other_folders_or_recorded_by_a_repository_are_left_alone(self) -> None:
        other = self.root / "other"
        other.mkdir()
        recorded = repository_admin.create_repository_record({"name": "Other", "type": "local", "path": str(other)})
        repository_shares.share_repository(REPOSITORIES[recorded["id"]])
        kept = REPOSITORIES[recorded["id"]]["metadata"]
        self.configure(kept["share"], kept["username"], os.path.realpath(self.folder))
        self.configure("abr-elsewh01$", "abr-smb-elsewh01", "/srv/elsewhere")
        self.broker.calls.clear()

        self.share()

        self.assertEqual([operation for operation, _ in self.broker.calls], ["add-share"])

    def test_a_shares_file_that_cannot_be_read_does_not_stop_the_share(self) -> None:
        self.conf.mkdir()

        with self.assertLogs("python.srv", level=logging.WARNING) as logs:
            self.share()

        self.assertIn("cannot be read", "\n".join(logs.output))
        self.assertEqual([operation for operation, _ in self.broker.calls], ["add-share"])

    def test_a_left_behind_share_that_cannot_be_removed_stops_the_new_one(self) -> None:
        self.configure("abr-orphan01$", "abr-smb-orphan01", os.path.realpath(self.folder))
        self.broker.error = broker_client.BrokerRefused("refused", "the system account abr-smb-orphan01 is not one AltaStor Backup made")

        error = self.refused(self.share)

        self.assertEqual(error.code, "repository_share_refused")
        self.assertEqual([operation for operation, _ in self.broker.calls], ["remove-share"])
        self.assertFalse(repository_shares.is_shared(self.stored()))


class RestoreTests(_SharesCase):
    def setUp(self) -> None:
        super().setUp()
        self.conf = self.root / "samba-shares.conf"
        environment = patch.dict("os.environ", {repository_shares.SHARES_CONF_ENV: str(self.conf)})
        environment.start()
        self.addCleanup(environment.stop)
        self.share()
        self.metadata = dict(self.stored()["metadata"])
        self.password = self.broker.calls[0][1]["password"]
        self.broker.calls.clear()

    def configure(self, share: str) -> None:
        self.conf.write_text(f"[{share}]\n    path = {os.path.realpath(self.folder)}\n    valid users = {self.metadata['username']}\n")

    def protect_stored(self) -> None:
        record = self.stored()
        repository_shares.persist_repository({**record, "metadata": {**record["metadata"], "share_protected": True, "share_passage": ["/srv"]}})

    def test_a_protected_share_is_restored_with_the_acl_entries_of_its_account(self) -> None:
        self.protect_stored()
        folder = os.path.realpath(self.folder)

        with patch.object(posix_acl, "grant_passage", return_value=["/home"]) as passage, \
                patch.object(posix_acl, "protect_tree", return_value=3) as tree, \
                self.assertLogs("python.srv", level=logging.INFO) as logs:
            outcome = repository_shares.restore_shares()

        self.assertEqual(outcome["restored"], ["Local-Repo-1"])
        self.assertEqual(self.broker.calls[0][1]["protected"], "yes")
        passage.assert_called_once_with(Path(folder), self.metadata["username"])
        tree.assert_called_once_with(Path(folder), self.metadata["username"])
        self.assertEqual(self.stored()["metadata"]["share_passage"], ["/home", "/srv"])
        self.assertTrue(self.stored()["metadata"]["share_protected"])
        self.assertIn("is protected again: 3 items limited to Read", "\n".join(logs.output))

    def test_a_protected_share_whose_acl_entries_cannot_be_given_is_restored_with_a_warning(self) -> None:
        self.protect_stored()
        refused = posix_acl.PosixAclError("the share account may not pass through /data")

        with patch.object(posix_acl, "grant_passage", side_effect=refused), patch.object(posix_acl, "protect_tree") as tree, \
                self.assertLogs("python.srv", level=logging.WARNING) as logs:
            outcome = repository_shares.restore_shares()

        self.assertEqual(outcome["restored"], ["Local-Repo-1"])
        tree.assert_not_called()
        self.assertIn("cannot use it: the share account may not pass through /data", "\n".join(logs.output))
        self.assertIn("abr repo share protect on", "\n".join(logs.output))
        self.assertEqual(self.stored()["metadata"]["share_passage"], ["/srv"])

    def test_the_folders_given_passage_are_kept_even_when_the_tree_then_fails(self) -> None:
        self.protect_stored()
        broken = posix_acl.PosixAclError("cannot change the ACL of /data/repo1/web: Input/output error")

        with patch.object(posix_acl, "grant_passage", return_value=["/home"]), \
                patch.object(posix_acl, "protect_tree", side_effect=broken), \
                self.assertLogs("python.srv", level=logging.WARNING) as logs:
            repository_shares.restore_shares()

        self.assertEqual(self.stored()["metadata"]["share_passage"], ["/home", "/srv"])
        self.assertIn("Input/output error", "\n".join(logs.output))

    def test_an_unprotected_share_is_restored_without_acl_entries(self) -> None:
        with patch.object(posix_acl, "grant_passage") as passage, patch.object(posix_acl, "protect_tree") as tree:
            repository_shares.restore_shares()

        passage.assert_not_called()
        tree.assert_not_called()

    def left_behind(self, share: str = "abr-other001$", user: str = "abr-smb-other001") -> None:
        self.conf.write_text(f"[{share}]\n    path = {os.path.realpath(self.folder)}\n    valid users = {user}\n")

    def test_a_share_another_catalog_left_on_the_folder_is_removed_before_the_restore(self) -> None:
        self.left_behind()

        with self.assertLogs("python.srv", level=logging.INFO) as logs:
            outcome = repository_shares.restore_shares()

        self.assertEqual(outcome, {"restored": ["Local-Repo-1"], "reset": [], "kept": []})
        self.assertEqual([operation for operation, _ in self.broker.calls], ["remove-share", "add-share"])
        self.assertEqual(self.broker.calls[0][1], {"share": "abr-other001$", "user": "abr-smb-other001"})
        self.assertEqual(self.broker.calls[1][1]["share"], self.metadata["share"])
        self.assertIn(
            "which no repository of this catalog records (a share made while the server stopped, or by a start on another "
            "catalog); it is removed first",
            "\n".join(logs.output),
        )

    def test_a_left_behind_share_that_cannot_be_removed_keeps_the_restore_for_the_next_start(self) -> None:
        self.left_behind()
        self.broker.error = broker_client.BrokerRefused("refused", "the system account abr-smb-other001 is not one AltaStor Backup made")

        with self.assertLogs("python.srv", level=logging.WARNING) as logs:
            outcome = repository_shares.restore_shares()

        self.assertEqual(outcome["kept"], ["Local-Repo-1"])
        self.assertEqual([operation for operation, _ in self.broker.calls], ["remove-share"])
        output = "\n".join(logs.output)
        self.assertIn(
            f"is not one AltaStor Backup made. Samba keeps sharing {os.path.realpath(self.folder)} as abr-other001$ for account "
            f"abr-smb-other001, which no repository of this catalog records; remove the [abr-other001$] section from {self.conf} "
            "and the account abr-smb-other001 by hand, then restart the server to put the share back",
            output,
        )
        self.assertNotIn("tried again", output)

    def test_a_broker_that_cannot_be_reached_keeps_the_restore_for_the_next_start(self) -> None:
        self.left_behind()
        self.broker.error = broker_client.BrokerUnavailable("connection refused")

        with self.assertLogs("python.srv", level=logging.WARNING) as logs:
            outcome = repository_shares.restore_shares()

        self.assertEqual(outcome["kept"], ["Local-Repo-1"])
        self.assertIn("could not be reached: connection refused", "\n".join(logs.output))
        self.assertIn("it is tried again when the server starts next time", "\n".join(logs.output))

    def test_an_account_the_broker_did_not_make_or_a_recorded_one_gets_no_acl_work(self) -> None:
        for user in ("alice", self.metadata["username"]):
            self.broker.calls.clear()
            self.left_behind(user=user)
            with (
                self.subTest(user=user),
                patch.object(posix_acl, "account_id", return_value=4242) as account,
                patch.object(posix_acl, "release_tree") as release,
                patch.object(posix_acl, "revoke_passage") as revoke,
                self.assertLogs("python.srv", level=logging.INFO),
            ):
                repository_shares.restore_shares()
            account.assert_not_called()
            release.assert_not_called()
            revoke.assert_not_called()

    def test_share_check_names_the_share_that_holds_the_folder(self) -> None:
        self.left_behind()

        problem = repository_shares.samba_serving_problem(self.stored())

        self.assertEqual(
            problem,
            f"Samba no longer serves {repository_shares.network_path(self.stored())}: {self.conf} has no share "
            f"{self.metadata['share']}, and Samba shares {os.path.realpath(self.folder)} as abr-other001$ for account "
            "abr-smb-other001, which no repository of this catalog records; the server removes it. The server puts it back "
            "when it starts",
        )

    def test_the_acl_entries_of_a_protected_left_behind_share_go_before_its_account(self) -> None:
        self.left_behind()
        folder = Path(os.path.realpath(self.folder))
        entry = posix_acl.Acl.of_mode(0o750).setting(posix_acl.USER, 5, 4242)

        with (
            patch.object(posix_acl, "account_id", return_value=4242),
            patch.object(posix_acl, "access_acl", return_value=entry),
            patch.object(posix_acl, "release_tree", return_value=7) as release,
            patch.object(posix_acl, "revoke_passage") as revoke,
            self.assertLogs("python.srv", level=logging.INFO),
        ):
            repository_shares.restore_shares()

        release.assert_called_once_with(folder, "abr-smb-other001")
        own = [str(parent) for parent in folder.parents if parent.stat().st_uid == os.geteuid()]
        revoke.assert_called_once_with(own, "abr-smb-other001")
        self.assertNotIn("/", own)
        self.assertEqual([operation for operation, _ in self.broker.calls], ["remove-share", "add-share"])

    def test_an_unprotected_or_vanished_left_behind_account_needs_no_acl_work(self) -> None:
        self.left_behind()
        plain = posix_acl.Acl.of_mode(0o750)

        for account in (patch.object(posix_acl, "account_id", return_value=4242), patch.object(posix_acl, "account_id", side_effect=posix_acl.PosixAclError("gone"))):
            self.broker.calls.clear()
            with (
                self.subTest(account=account),
                account,
                patch.object(posix_acl, "access_acl", return_value=plain),
                patch.object(posix_acl, "release_tree") as release,
                patch.object(posix_acl, "revoke_passage") as revoke,
                self.assertLogs("python.srv", level=logging.INFO),
            ):
                repository_shares.restore_shares()
            release.assert_not_called()
            revoke.assert_not_called()
            self.left_behind()

    def test_acl_entries_that_cannot_be_taken_off_are_named_and_the_share_still_goes(self) -> None:
        self.left_behind()
        entry = posix_acl.Acl.of_mode(0o750).setting(posix_acl.USER, 5, 4242)

        with (
            patch.object(posix_acl, "account_id", return_value=4242),
            patch.object(posix_acl, "access_acl", return_value=entry),
            patch.object(posix_acl, "release_tree", side_effect=posix_acl.PosixAclError("Input/output error")),
            patch.object(posix_acl, "revoke_passage") as revoke,
            self.assertLogs("python.srv", level=logging.WARNING) as logs,
        ):
            outcome = repository_shares.restore_shares()

        revoke.assert_called_once()
        self.assertEqual(outcome["restored"], ["Local-Repo-1"])
        self.assertIn("The ACL entries of abr-smb-other001 on", "\n".join(logs.output))
        self.assertIn("could not all be removed: Input/output error", "\n".join(logs.output))

    def test_a_share_samba_no_longer_has_is_restored_with_the_stored_names_and_password(self) -> None:
        with self.assertLogs("python.srv", level=logging.INFO) as logs:
            outcome = repository_shares.restore_shares()

        self.assertEqual(outcome, {"restored": ["Local-Repo-1"], "reset": [], "kept": []})
        self.assertEqual(
            self.broker.calls,
            [("add-share", {"share": self.metadata["share"], "user": self.metadata["username"], "password": self.password, "path": os.path.realpath(self.folder)})],
        )
        self.assertEqual(self.stored()["metadata"], self.metadata)
        self.assertIn("Restored the share", "\n".join(logs.output))
        self.assertFalse(any(self.password in line for line in logs.output))

    def test_a_lost_include_line_is_put_back_at_the_start(self) -> None:
        self.configure(self.metadata["share"])
        self.lose_include()
        self.broker.extra["include-shares"] = {"included": True, "shares": [self.metadata["share"]]}

        with self.assertLogs(repository_shares.logger, "WARNING") as logs:
            outcome = repository_shares.restore_shares()

        self.assertEqual(self.broker.calls, [("include-shares", {})])
        self.assertEqual(outcome, {"restored": [], "reset": [], "kept": []})
        self.assertIn("no longer includes", "\n".join(logs.output))
        self.assertIn("the line is put back", "\n".join(logs.output))

    def test_a_share_missing_and_the_line_lost_are_both_put_back(self) -> None:
        self.lose_include()

        with self.assertLogs("python.srv", level=logging.INFO):
            outcome = repository_shares.restore_shares()

        self.assertEqual([operation for operation, _ in self.broker.calls], ["add-share", "include-shares"])
        self.assertEqual(outcome["restored"], ["Local-Repo-1"])

    def test_a_refused_include_is_logged_and_tried_at_the_next_start(self) -> None:
        self.configure(self.metadata["share"])
        self.lose_include()
        self.broker.error = broker_client.BrokerRefused("refused", "smbd is not running")

        with self.assertLogs(repository_shares.logger, "WARNING") as logs:
            repository_shares.restore_shares()

        self.assertIn("tried again when the server starts", "\n".join(logs.output))

    def test_the_line_in_place_needs_no_broker_call(self) -> None:
        self.configure(self.metadata["share"])

        repository_shares.restore_shares()

        self.assertEqual(self.broker.calls, [])

    def test_a_share_samba_has_is_left_alone(self) -> None:
        self.configure(self.metadata["share"])

        self.assertEqual(repository_shares.restore_shares(), {"restored": [], "reset": [], "kept": []})
        self.assertEqual(self.broker.calls, [])

    def test_a_shares_file_that_cannot_be_read_restores_nothing_and_resets_nothing(self) -> None:
        self.conf.mkdir()

        with self.assertLogs("python.srv", level=logging.WARNING) as logs:
            repository_shares.restore_shares()

        self.assertEqual(self.broker.calls, [])
        self.assertTrue(repository_shares.is_shared(self.stored()))
        self.assertIn("are not checked against Samba", "\n".join(logs.output))

    def test_a_password_the_key_cannot_decrypt_resets_the_repository_and_removes_the_account(self) -> None:
        REPOSITORIES[self.repository["id"]]["metadata"]["password"] = "abr-enc:v1:not-a-token"

        with self.assertLogs("python.srv", level=logging.WARNING) as logs:
            outcome = repository_shares.restore_shares()

        self.assertEqual(outcome["reset"], ["Local-Repo-1"])
        self.assertEqual(self.broker.calls, [("remove-share", {"share": self.metadata["share"], "user": self.metadata["username"]})])
        self.assertEqual(self.stored()["type"], "local")
        self.assertIn("cannot be decrypted", "\n".join(logs.output))

    def test_the_reset_goes_ahead_even_when_the_account_cannot_be_removed(self) -> None:
        REPOSITORIES[self.repository["id"]]["metadata"]["password"] = "abr-enc:v1:not-a-token"
        self.broker.error = broker_client.BrokerUnavailable("nothing listens")

        with self.assertLogs("python.srv", level=logging.WARNING) as logs:
            repository_shares.restore_shares()

        self.assertEqual(self.stored()["type"], "local")
        self.assertIn(f"the account {self.metadata['username']} is left in Samba", "\n".join(logs.output))

    def test_a_refusing_or_absent_broker_keeps_the_share_for_the_next_start(self) -> None:
        for error in (broker_client.BrokerRefused("refused", "smbd is not running"), broker_client.BrokerUnavailable("nothing listens")):
            with self.subTest(error=type(error).__name__):
                self.broker.error = error
                with self.assertLogs("python.srv", level=logging.WARNING) as logs:
                    outcome = repository_shares.restore_shares()
                self.assertEqual(outcome["kept"], ["Local-Repo-1"])
                self.assertEqual(self.stored()["metadata"], self.metadata)
                self.assertIn("tried again when the server starts next time", "\n".join(logs.output))

    def test_only_the_missing_shares_are_restored_and_repositories_not_shared_are_skipped(self) -> None:
        second = self.root / "second"
        second.mkdir()
        other = repository_admin.create_repository_record({"name": "Other", "type": "local", "path": str(second)})
        third = self.root / "third"
        third.mkdir()
        repository_admin.create_repository_record({"name": "Plain", "type": "local", "path": str(third)})
        repository_shares.share_repository(REPOSITORIES[other["id"]])
        self.configure(REPOSITORIES[other["id"]]["metadata"]["share"])
        self.broker.calls.clear()

        outcome = repository_shares.restore_shares()

        self.assertEqual(outcome["restored"], ["Local-Repo-1"])
        self.assertEqual([arguments["share"] for _operation, arguments in self.broker.calls], [self.metadata["share"]])

    def test_nothing_shared_reads_nothing(self) -> None:
        repository_shares.unshare_repository(self.stored())
        self.broker.calls.clear()

        with patch.object(repository_shares, "_read_configured_shares") as read:
            self.assertEqual(repository_shares.restore_shares(), {"restored": [], "reset": [], "kept": []})
        read.assert_not_called()

    def test_the_background_run_logs_a_crash_instead_of_raising(self) -> None:
        with patch.object(repository_shares, "restore_shares", side_effect=RuntimeError("boom")), self.assertLogs("python.srv", level=logging.ERROR) as logs:
            repository_shares.restore_shares_in_background().join(5)

        self.assertIn("Could not check the shares of the repositories against Samba", "\n".join(logs.output))


class StartupRestoreTests(unittest.TestCase):
    def test_the_server_starts_the_restore_when_it_starts(self) -> None:
        from fastapi.testclient import TestClient

        from python.srv.backup_server import app

        with patch.object(repository_shares, "restore_shares_in_background") as restore, patch.dict(
            "os.environ", {"ABR_BOOTSTRAP_ADMIN_USER": "admin", "ABR_BOOTSTRAP_ADMIN_PASSWORD": "Sup3rSecretPW"}
        ), TestClient(app):
            pass

        restore.assert_called_once_with()


class BrokerErrorTests(_SharesCase):
    def assert_unchanged(self, before: str) -> None:
        self.assertEqual(json.dumps(self.stored(), sort_keys=True), before)

    def test_each_broker_answer_becomes_an_api_error_and_changes_nothing(self) -> None:
        cases = [
            (broker_client.BrokerUnavailable("nothing listens on /run/altastor-backup-shares.sock"), 503, "repository_share_unavailable", "altastor-backup-shares.socket"),
            (broker_client.BrokerBusy("closed every connection unread for 15 s"), 503, "repository_share_unavailable", "the shares broker is busy"),
            (broker_client.BrokerRefused("refused", "smbd is not running"), 409, "repository_share_refused", "smbd is not running"),
            (broker_client.BrokerRefused("not_permitted", "uid 1000 may not use this broker"), 503, "repository_share_unavailable", "refused this server"),
            (broker_client.BrokerRefused("failed", "smbcontrol smbd failed"), 500, "repository_share_failed", "smbcontrol smbd failed"),
            (broker_client.BrokerRefused("invalid_request", "unknown operation"), 500, "repository_share_failed", "unknown operation"),
        ]
        before = json.dumps(self.stored(), sort_keys=True)
        for exception, status, code, text in cases:
            with self.subTest(code=code, text=text):
                self.broker.error = exception
                error = self.refused(self.share)
                self.assertEqual((error.status_code, error.code), (status, code))
                self.assertIn("The share of Local-Repo-1 could not be created", error.message)
                self.assertIn(text, error.message)
                self.assert_unchanged(before)

    def test_a_busy_broker_does_not_send_the_administrator_to_the_package(self) -> None:
        self.broker.error = broker_client.BrokerBusy("/run/altastor-backup-shares.sock closed every connection unread for 15 s")

        error = self.refused(self.share)

        self.assertIn("Try again in a few seconds", error.message)
        self.assertIn("journalctl -u 'altastor-backup-shares@*'", error.message)
        self.assertNotIn("could not be reached", error.message)
        self.assertNotIn("altastor-backup-server package", error.message)

    def test_the_socket_and_the_timeout_come_from_the_settings(self) -> None:
        with patch.dict("os.environ", {repository_shares.SOCKET_ENV: "/tmp/elsewhere.sock", repository_shares.TIMEOUT_ENV: "7"}), patch.object(
            repository_shares.broker_client, "call", return_value={}
        ) as call:
            self.share()

        self.assertEqual(call.call_args.args[0], "/tmp/elsewhere.sock")
        self.assertEqual(call.call_args.kwargs["timeout"], 7)

    def test_the_socket_defaults_to_the_package_one(self) -> None:
        with patch.dict("os.environ", {repository_shares.SOCKET_ENV: ""}):
            self.assertEqual(repository_shares.broker_socket(), "/run/altastor-backup-shares.sock")


class InUseTests(_SharesCase):
    def task(self, task_id: str, status: str = "running", **fields) -> None:
        TASKS[task_id] = {"id": task_id, "status": status, "task_type": "backup", **fields}

    def test_sharing_and_unsharing_wait_for_sessions_that_use_the_repository(self) -> None:
        JOBS["nightly"] = {"id": "nightly", "name": "Nightly", "repo_id": self.repository["id"]}
        JOBS["copy"] = {"id": "copy", "name": "Copy", "repo_id": "elsewhere", "source_repository_ids": [self.repository["id"]]}
        JOBS["copy-of-copy"] = {"id": "copy-of-copy", "repo_id": "far", "source_job_ids": ["copy"]}
        cases = {
            "a backup into it": {"job_id": "nightly"},
            "a copy from it": {"job_id": "copy"},
            "a copy of a copy from it": {"job_id": "copy-of-copy"},
            "a verify of its chain": {"parameters": {"repository_id": self.repository["id"]}},
            "a restore from it": {"parameters": {"restore": {"source": {"repository_ids": [self.repository["id"]]}}}},
        }
        for label, fields in cases.items():
            with self.subTest(label):
                TASKS.clear()
                self.task("t-1", **fields)
                error = self.refused(self.share)
                self.assertEqual((error.status_code, error.code), (409, "repository_share_busy"))
                self.assertEqual(error.details["sessions"], ["t-1"])
        self.assertEqual(self.broker.calls, [])

    def test_finished_sessions_and_sessions_of_other_repositories_do_not_stop_it(self) -> None:
        JOBS["other"] = {"id": "other", "repo_id": "elsewhere"}
        self.task("done", status="completed", parameters={"repository_id": self.repository["id"]})
        self.task("other", job_id="other")

        self.share()

        self.assertEqual([operation for operation, _ in self.broker.calls], ["add-share"])

    def test_a_queued_session_stops_the_unshare_too(self) -> None:
        self.share()
        self.task("t-1", status="queued", parameters={"repository_id": self.repository["id"]})

        self.assertEqual(self.refused(self.unshare).code, "repository_share_busy")


class ProtectTests(_SharesCase):
    def setUp(self) -> None:
        super().setUp()
        self.share()
        if not self.keeps_acls():
            self.skipTest("the file system of the temporary folder does not keep POSIX ACLs")
        self.uid = pwd.getpwnam("nobody").pw_uid
        parents = open_above(self.root)
        parents.start()
        self.addCleanup(parents.stop)
        account = patch.object(posix_acl, "account_id", return_value=self.uid)
        account.start()
        self.addCleanup(account.stop)
        check = patch.object(repository_shares, "check_share", return_value={"checked": True, "message": "Probed."})
        self.check = check.start()
        self.addCleanup(check.stop)
        lock_pass = patch.object(session_lock, "request_lock_pass")
        self.lock_pass = lock_pass.start()
        self.addCleanup(lock_pass.stop)
        self.broker.calls.clear()

    def keeps_acls(self) -> bool:
        try:
            posix_acl.check_support(self.folder)
        except posix_acl.PosixAclError:
            return False
        return True

    def protect(self, protected: bool = True) -> dict:
        return repository_shares.protect_share(self.stored(), protected)

    def share_entry(self, path: Path):
        return posix_acl.access_acl(path).get(posix_acl.USER, self.uid)

    def test_protecting_gives_the_account_read_moves_the_share_and_locks_the_sessions_in_the_background(self) -> None:
        session = self.folder / "web" / "task-1"
        session.mkdir(parents=True)
        (session / "disk0.abrd").write_bytes(b"x")

        result = self.protect()

        metadata = self.stored()["metadata"]
        self.assertEqual(
            self.broker.calls,
            [("protect-share", {"share": metadata["share"], "user": metadata["username"], "protected": "yes"})],
        )
        self.assertTrue(result["protected"])
        self.assertTrue(metadata["share_protected"])
        self.assertEqual(self.share_entry(session / "disk0.abrd").perm, posix_acl.READ)
        self.assertEqual(self.share_entry(self.folder).perm, posix_acl.RX)
        self.assertIn("may write only into the session of a running backup", result["message"])
        self.assertTrue(result["message"].endswith("Probed."))
        self.check.assert_called_once()
        self.lock_pass.assert_called_once_with()

    def test_a_share_that_fails_its_check_is_put_back_as_it_was(self) -> None:
        self.check.side_effect = repository_shares._check_failed("\\\\host\\abr-x$ does not lock sessions: refused")

        error = self.refused(self.protect)

        self.assertEqual((error.status_code, error.code), (409, "repository_share_check_failed"))
        self.assertTrue(error.message.endswith("does not lock sessions: refused. Local-Repo-1 is left unprotected"))
        self.assertEqual([arguments["protected"] for _, arguments in self.broker.calls], ["yes", "no"])
        self.assertNotIn("share_protected", self.stored()["metadata"])
        self.assertIsNone(self.share_entry(self.folder))

    def test_a_file_system_without_acls_is_refused_before_samba_is_touched(self) -> None:
        refusal = posix_acl.PosixAclError("the file system of /srv does not keep POSIX ACLs")
        with patch.object(posix_acl, "check_support", side_effect=refusal):
            error = self.refused(self.protect)

        self.assertEqual((error.status_code, error.code), (409, "repository_share_not_protected"))
        self.assertIn("Local-Repo-1 cannot be protected: the file system of /srv does not keep", error.message)
        self.assertEqual(self.broker.calls, [])

    def test_the_way_back_moves_the_share_first_and_takes_the_entries_off_with_a_warning(self) -> None:
        self.protect()
        self.broker.calls.clear()

        result = self.protect(False)

        self.assertEqual([arguments["protected"] for _, arguments in self.broker.calls], ["no"])
        self.assertFalse(result["protected"])
        self.assertIsNone(self.share_entry(self.folder))
        self.assertIn("are no longer protected", result["warnings"][0])

    def test_moving_out_of_the_protected_mode_forgets_that_the_sessions_were_locked(self) -> None:
        self.protect()
        repository_id = str(self.stored()["id"])
        locked = {"state": "locked", "locked_at": "2026-12-09T10:00:00+00:00", "items": 3, "seconds": 0.1}
        BACKUPS["p-1"] = {"id": "p-1", "repository_id": repository_id, "session_lock": dict(locked)}
        BACKUPS["p-other"] = {"id": "p-other", "repository_id": "elsewhere", "session_lock": dict(locked)}
        self.addCleanup(BACKUPS.clear)

        self.protect(False)

        self.assertIsNone(BACKUPS["p-1"]["session_lock"])
        self.assertEqual(BACKUPS["p-other"]["session_lock"], locked)

    def test_removing_a_protected_share_forgets_that_the_sessions_were_locked(self) -> None:
        self.protect()
        repository_id = str(self.stored()["id"])
        locked = {"state": "locked", "locked_at": "2026-12-09T10:00:00+00:00", "items": 3, "seconds": 0.1}
        BACKUPS["p-1"] = {"id": "p-1", "repository_id": repository_id, "session_lock": dict(locked)}
        self.addCleanup(BACKUPS.clear)

        self.unshare()

        self.assertIsNone(BACKUPS["p-1"]["session_lock"])

    def test_protection_waits_for_the_sessions_that_use_the_repository(self) -> None:
        TASKS["t-1"] = {"id": "t-1", "status": "running", "parameters": {"repository_id": self.repository["id"]}}

        for protected in (True, False):
            with self.subTest(protected=protected):
                self.assertEqual(self.refused(lambda: self.protect(protected)).code, "repository_share_busy")
        self.assertEqual(self.broker.calls, [])

    def test_a_repository_that_is_not_shared_cannot_be_protected(self) -> None:
        self.unshare()

        self.assertEqual(self.refused(self.protect).code, "repository_not_shared")

    def test_removing_a_protected_share_takes_the_entries_off_before_the_account(self) -> None:
        self.protect()
        passage = self.stored()["metadata"]["share_passage"]
        self.assertEqual(passage, [str(self.root)])
        self.assertIsNotNone(self.share_entry(self.root))

        self.unshare()

        self.assertIsNone(self.share_entry(self.folder))
        for parent in passage:
            self.assertIsNone(self.share_entry(Path(parent)))
        self.assertNotIn("share_protected", self.stored()["metadata"])

    def held(self) -> list[str]:
        items = [self.root, *(path for path in self.root.rglob("*") if not path.is_symlink())]
        held = [str(path) for path in items if self.share_entry(path) is not None]
        held += [f"default {path}" for path in items if path.is_dir() and (posix_acl.default_acl(path) or posix_acl.Acl.of_mode(0)).get(posix_acl.USER, self.uid) is not None]
        return held

    def refusing(self, name: str):
        write = posix_acl._write

        def refuse(path, which, acl):
            if Path(path).name == name:
                raise posix_acl.PosixAclError(f"cannot change the ACL of {path}: it belongs to root")
            return write(path, which, acl)

        return patch.object(posix_acl, "_write", side_effect=refuse)

    def give_entries(self) -> None:
        user = self.stored()["metadata"]["username"]
        posix_acl.grant_passage(self.folder, user)
        posix_acl.protect_tree(self.folder, user)

    def test_a_refused_protection_takes_back_the_entries_it_gave(self) -> None:
        session = self.folder / "job" / "task-1"
        session.mkdir(parents=True)
        (session / "disk0.abrd").write_bytes(b"x")
        (self.folder / "zz-note.txt").write_text("root")

        with self.refusing("zz-note.txt"):
            error = self.refused(self.protect)

        self.assertEqual((error.status_code, error.code), (409, "repository_share_not_protected"))
        self.assertIn("Local-Repo-1 cannot be protected: cannot change the ACL of", error.message)
        self.assertEqual(self.held(), [])
        self.assertEqual(self.broker.calls, [])
        self.assertNotIn("share_protected", self.stored()["metadata"])
        self.assertNotIn("share_passage", self.stored()["metadata"])
        self.lock_pass.assert_not_called()

    def test_a_refused_protection_of_a_protected_share_keeps_its_entries(self) -> None:
        self.protect()
        (self.folder / "zz-note.txt").write_text("root")

        with self.refusing("zz-note.txt"):
            self.assertEqual(self.refused(self.protect).code, "repository_share_not_protected")

        self.assertEqual(self.share_entry(self.folder).perm, posix_acl.RX)
        self.assertIsNotNone(self.share_entry(self.root))
        self.assertTrue(self.stored()["metadata"]["share_protected"])
        self.assertEqual(self.stored()["metadata"]["share_passage"], [str(self.root)])

    def test_removing_an_unprotected_share_takes_off_the_entries_its_account_holds(self) -> None:
        (self.folder / "job").mkdir()
        (self.folder / "job" / "disk0.abrd").write_bytes(b"x")
        self.give_entries()
        self.assertIn(str(self.root), self.held())

        self.unshare()

        self.assertEqual(self.held(), [])
        self.assertEqual(self.broker.calls[-1][0], "remove-share")
        self.assertFalse(repository_shares.is_shared(self.stored()))

    def test_removing_a_shared_repository_takes_off_the_entries_of_its_account(self) -> None:
        self.give_entries()

        repository_admin.remove_repository_record(self.repository["id"])

        self.assertEqual(self.held(), [])
        self.assertEqual(self.broker.calls[-1][0], "remove-share")
        self.assertNotIn(self.repository["id"], REPOSITORIES)

    def test_entries_the_tree_keeps_do_not_keep_the_folders_above_from_being_freed(self) -> None:
        self.protect()

        with (
            patch.object(posix_acl, "release_tree", side_effect=posix_acl.PosixAclError("Input/output error")),
            self.assertLogs("python.srv", level=logging.WARNING) as logs,
        ):
            self.unshare()

        self.assertIsNone(self.share_entry(self.root))
        self.assertIn("could not all be removed: Input/output error", "\n".join(logs.output))
        self.assertEqual(self.broker.calls[-1][0], "remove-share")

    def test_a_share_whose_folder_is_gone_still_frees_the_folders_above(self) -> None:
        self.protect()
        self.folder.rmdir()

        with self.assertNoLogs("python.srv", level=logging.WARNING):
            self.unshare()

        self.assertIsNone(self.share_entry(self.root))
        self.assertEqual(self.broker.calls[-1][0], "remove-share")

    def test_a_refused_protection_leaves_the_catalog_record_alone(self) -> None:
        before = dict(self.stored())
        (self.folder / "zz-note.txt").write_text("root")

        with self.refusing("zz-note.txt"), patch.object(repository_shares, "persist_repository") as persist:
            self.refused(self.protect)

        persist.assert_not_called()
        self.assertEqual(self.stored(), before)

    def test_a_folder_that_cannot_be_reached_does_not_stop_the_removal(self) -> None:
        self.protect()
        self.root.chmod(0o600)
        self.addCleanup(self.root.chmod, 0o700)

        with self.assertLogs("python.srv", level=logging.WARNING) as logs:
            self.unshare()

        self.root.chmod(0o700)
        self.assertIn("could not all be removed: [Errno 13] Permission denied", "\n".join(logs.output))
        self.assertIsNone(self.share_entry(self.root))
        self.assertEqual(self.broker.calls[-1][0], "remove-share")
        self.assertFalse(repository_shares.is_shared(self.stored()))

    def test_an_item_that_cannot_be_looked_at_is_named_and_the_removal_goes_on(self) -> None:
        (self.folder / "job").mkdir()
        (self.folder / "job" / "disk0.abrd").write_bytes(b"x")
        self.give_entries()
        (self.folder / "job").chmod(0o600)
        self.addCleanup((self.folder / "job").chmod, 0o700)

        with self.assertLogs("python.srv", level=logging.WARNING) as logs:
            self.unshare()

        self.assertIsNone(self.share_entry(self.root))
        self.assertIn("could not all be removed", "\n".join(logs.output))
        self.assertEqual(self.broker.calls[-1][0], "remove-share")
        self.assertFalse(repository_shares.is_shared(self.stored()))

    def test_a_protected_share_is_restored_in_its_mode(self) -> None:
        self.protect()
        self.broker.calls.clear()

        repository_shares.restore_shares()

        self.assertEqual(self.broker.calls[0][0], "add-share")
        self.assertEqual(self.broker.calls[0][1]["protected"], "yes")


class ProtectedCheckTests(_SharesCase):
    def setUp(self) -> None:
        super().setUp()
        self.share()
        self.serve()
        stored = self.stored()
        REPOSITORIES[stored["id"]] = {**stored, "metadata": {**stored["metadata"], "share_protected": True}}
        self.smbclient = _SmbClient(self.folder)
        for target, name, value in (
            (repository_shares.subprocess, "run", {"side_effect": self.smbclient}),
            (repository_shares.shutil, "which", {"return_value": "/usr/bin/smbclient"}),
        ):
            handle = patch.object(target, name, **value)
            handle.start()
            self.addCleanup(handle.stop)

    def check(self) -> dict:
        return repository_shares.check_share(self.stored())

    def probe(self, *commands: str) -> list[str | None]:
        answers: list[str | None] = []

        def probe_share(folder, account, as_share):
            answers.extend(as_share(command) for command in commands)
            return posix_acl.ProbeReport(None, 0.5)

        with patch.object(posix_acl, "probe_share", side_effect=probe_share):
            result = self.check()
        self.assertIn("a probe session was opened, written through the share, locked and refused", result["message"])
        return answers

    def test_a_protected_share_is_checked_with_a_probe_session_as_its_account(self) -> None:
        self.assertEqual(self.probe('mkdir "x"'), [None])
        self.assertEqual(self.smbclient.auth[0][0].splitlines()[0], f"username={self.stored()['metadata']['username']}")

    def test_a_refused_operation_is_an_answer_for_the_probe(self) -> None:
        self.smbclient.status = "NT_STATUS_ACCESS_DENIED opening remote file \\x\n"

        self.assertIn("NT_STATUS_ACCESS_DENIED", self.probe('put "a" "x"')[0])

    def test_a_share_that_is_not_reached_at_all_is_named_as_by_the_plain_check(self) -> None:
        self.smbclient.status = "session setup failed: NT_STATUS_LOGON_FAILURE\n"

        with patch.object(posix_acl, "probe_share", side_effect=lambda folder, account, as_share: as_share("ls")):
            error = self.refused(self.check)

        self.assertIn("Samba refuses the share's account", error.message)

    def test_an_unmet_expectation_fails_the_check_with_its_reason(self) -> None:
        failed = posix_acl.ProbeFailed("the share account abr-smb-x can write into the repository's folder")
        with patch.object(posix_acl, "probe_share", side_effect=failed):
            error = self.refused(self.check)

        self.assertEqual((error.status_code, error.code), (409, "repository_share_check_failed"))
        self.assertIn("does not lock sessions: the share account abr-smb-x can write", error.message)


class UnshareTests(_SharesCase):
    def test_unsharing_removes_the_share_and_the_account_and_keeps_the_repository_local(self) -> None:
        self.share()
        share, user = self.stored()["metadata"]["share"], self.stored()["metadata"]["username"]

        self.unshare()

        self.assertEqual(self.broker.calls[-1], ("remove-share", {"share": share, "user": user}))
        metadata = self.stored()["metadata"]
        self.assertEqual(self.stored()["type"], "local")
        self.assertEqual([metadata[field] for field in ("server", "share", "username", "password", "support_hyperv")], [None, None, None, None, False])

    def test_unsharing_a_repository_that_is_not_shared_runs_nothing(self) -> None:
        self.unshare()

        self.assertEqual(self.broker.calls, [])

    def test_unsharing_is_refused_while_hyperv_jobs_back_up_into_it(self) -> None:
        self.share()
        JOBS["hv-job"] = {"id": "hv-job", "name": "HV-nightly", "repo_id": self.repository["id"], "inventory_id": "hv"}

        error = self.refused(self.unshare)

        self.assertEqual((error.status_code, error.code), (409, "repository_share_used_by_hyperv_jobs"))
        self.assertEqual(error.details["jobs"], ["HV-nightly"])
        self.assertTrue(repository_shares.is_shared(self.stored()))

    def test_vcenter_jobs_do_not_keep_the_share(self) -> None:
        self.share()
        JOBS["vc-job"] = {"id": "vc-job", "name": "VC-nightly", "repo_id": self.repository["id"], "inventory_id": "vc"}

        self.unshare()

        self.assertFalse(repository_shares.is_shared(self.stored()))

    def test_a_broker_failure_keeps_the_share_in_the_catalog(self) -> None:
        self.share()
        self.broker.error = broker_client.BrokerRefused("failed", "smbcontrol smbd failed")

        self.assertEqual(self.refused(self.unshare).code, "repository_share_failed")
        self.assertTrue(repository_shares.is_shared(self.stored()))

    def test_removing_a_shared_repository_removes_its_share(self) -> None:
        self.share()
        share = self.stored()["metadata"]["share"]

        repository_admin.remove_repository_record(self.repository["id"])

        self.assertEqual(self.broker.calls[-1][0], "remove-share")
        self.assertEqual(self.broker.calls[-1][1]["share"], share)
        self.assertNotIn(self.repository["id"], REPOSITORIES)

    def test_removing_a_repository_that_is_not_shared_runs_nothing(self) -> None:
        repository_admin.remove_repository_record(self.repository["id"])

        self.assertEqual(self.broker.calls, [])


class ManagedShareTests(_SharesCase):
    def test_the_share_of_a_shared_repository_cannot_be_edited_by_hand(self) -> None:
        self.share()

        error = self.refused(lambda: repository_admin.edit_repository_record(self.repository["id"], {"password": "mine", "username": "me", "path": "/srv"}))

        self.assertEqual((error.status_code, error.code), (409, "repository_share_managed"))
        self.assertEqual(error.details["fields"], ["password", "path", "username"])
        self.assertEqual(repository_admin.edit_repository_record(self.repository["id"], {"description": "Ours"})["description"], "Ours")

    def test_a_repository_that_is_not_shared_is_edited_as_before(self) -> None:
        edited = repository_admin.edit_repository_record(self.repository["id"], {"description": "Local"})

        self.assertEqual(edited["description"], "Local")


class ListTests(_SharesCase):
    def test_local_and_shared_repositories_are_listed_by_path_without_a_password(self) -> None:
        second = self.root / "a-first"
        second.mkdir()
        other = repository_admin.create_repository_record({"name": "Local-Repo-0", "type": "local", "path": str(second)})
        self.share()
        REPOSITORIES["s3"] = {"id": "s3", "name": "Cloud", "type": "s3", "metadata": {}}

        items = repository_shares.list_shares()["items"]

        self.assertEqual([item["id"] for item in items], [other["id"], self.repository["id"]])
        self.assertEqual([item["shared"] for item in items], [False, True])
        self.assertEqual(items[0]["network_path"], None)
        self.assertTrue(items[1]["network_path"].endswith(self.stored()["metadata"]["share"]))
        self.assertNotIn("password", json.dumps(items))


class ServerAddressTests(_SharesCase):
    def setUp(self) -> None:
        super().setUp()
        HYPERVISORS["hv"]["metadata"] = {"host": "hv-01.example"}
        HYPERVISORS["hv2"] = {"id": "hv2", "name": "Hyper-V 2", "kind": "hyperv", "type": "hyper-v", "metadata": {"host": "hv-02.example"}}
        HYPERVISORS["vc"]["metadata"] = {"host": "vcenter.example"}
        self.routes = {"hv-01.example": "192.0.2.5", "hv-02.example": "192.0.2.6"}
        toward = patch.object(repository_shares, "appliance_address_toward", side_effect=self.toward)
        self.asked = toward.start()
        self.addCleanup(toward.stop)
        default = patch.object(repository_shares, "_default_route_address", return_value="198.51.100.9")
        self.default = default.start()
        self.addCleanup(default.stop)

    def toward(self, host: str) -> str:
        if host not in self.routes:
            raise repository_shares.VhdxToolError(f"This backup server has no route to Hyper-V host {host}")
        return self.routes[host]

    def test_the_share_is_shown_stored_and_checked_by_the_address_the_hosts_are_given(self) -> None:
        shared = self.share()
        share = shared["metadata"]["share"]

        self.assertEqual(self.stored()["metadata"]["server"], "192.0.2.5")
        self.assertEqual(repository_shares.network_path(self.stored()), f"\\\\192.0.2.5\\{share}")
        self.assertEqual(repository_shares.share_view(self.stored())["network_path"], f"\\\\192.0.2.5\\{share}")
        self.assertEqual(repository_records.resolve_repository(record_id=self.repository["id"])["server"], "192.0.2.5")
        self.assertEqual([call.args[0] for call in self.asked.call_args_list], ["hv-01.example"])

    def test_a_repository_shared_by_the_host_name_before_is_shown_by_the_address(self) -> None:
        self.share()
        self.stored()["metadata"]["server"] = "appliance"
        share = self.stored()["metadata"]["share"]

        self.assertEqual(repository_shares.network_path(self.stored()), f"\\\\192.0.2.5\\{share}")
        self.assertEqual(repository_records.resolve_repository(record_id=self.repository["id"])["server"], "192.0.2.5")

    def test_a_host_without_a_route_is_passed_over_for_the_next_one(self) -> None:
        del self.routes["hv-01.example"]

        self.assertEqual(repository_shares.share_server(), "192.0.2.6")

    def test_without_a_reachable_hyperv_host_the_default_route_address_is_used(self) -> None:
        self.routes.clear()

        self.assertEqual(repository_shares.share_server(), "198.51.100.9")
        self.assertNotIn("vcenter.example", [call.args[0] for call in self.asked.call_args_list])

    def test_without_any_route_the_host_name_is_left(self) -> None:
        self.routes.clear()
        self.default.return_value = None

        with patch.object(repository_shares.socket, "getfqdn", return_value="appliance.example"):
            self.assertEqual(repository_shares.share_server(), "appliance.example")

    def test_the_address_is_worked_out_again_only_after_a_minute(self) -> None:
        with patch.object(repository_shares.time, "monotonic", side_effect=[100.0, 130.0, 161.0]):
            self.assertEqual(repository_shares.share_server(), "192.0.2.5")
            self.routes["hv-01.example"] = "192.0.2.7"
            self.assertEqual(repository_shares.share_server(), "192.0.2.5")
            self.assertEqual(repository_shares.share_server(), "192.0.2.7")

    def test_the_name_the_administrator_set_is_shown_stored_and_checked_without_working_out_an_address(self) -> None:
        with patch.dict("os.environ", {vhdx_tool.SHARES_SERVER_NAME_ENV: "backup.example.test"}):
            self.share()
            share = self.stored()["metadata"]["share"]

            self.assertEqual(self.stored()["metadata"]["server"], "backup.example.test")
            self.assertEqual(repository_shares.network_path(self.stored()), f"\\\\backup.example.test\\{share}")
            self.assertEqual(repository_records.resolve_repository(record_id=self.repository["id"])["server"], "backup.example.test")
        self.asked.assert_not_called()

    def test_a_name_set_later_wins_over_an_address_worked_out_before(self) -> None:
        self.assertEqual(repository_shares.share_server(), "192.0.2.5")

        with patch.dict("os.environ", {vhdx_tool.SHARES_SERVER_NAME_ENV: "backup.example.test"}):
            self.assertEqual(repository_shares.share_server(), "backup.example.test")

    def test_a_setting_that_is_not_a_name_is_refused_but_the_repository_is_still_shown(self) -> None:
        self.share()
        stored_server = self.stored()["metadata"]["server"]

        with patch.dict("os.environ", {vhdx_tool.SHARES_SERVER_NAME_ENV: "backup server"}):
            error = self.refused(repository_shares.list_shares)
            info = repository_records.resolve_repository(record_id=self.repository["id"])

        self.assertEqual((error.status_code, error.code), (409, "invalid_share_server_name"))
        self.assertIn(vhdx_tool.SHARES_SERVER_NAME_ENV, error.message)
        self.assertEqual(info["server"], stored_server)

    def test_a_setting_that_is_not_a_name_makes_no_share_in_samba(self) -> None:
        with patch.dict("os.environ", {vhdx_tool.SHARES_SERVER_NAME_ENV: "backup server"}):
            error = self.refused(self.share)

        self.assertEqual(error.code, "invalid_share_server_name")
        self.assertEqual(self.broker.calls, [])
        self.assertFalse(repository_shares.is_shared(self.stored()))

    def test_an_smb_repository_added_by_hand_keeps_its_own_server(self) -> None:
        REPOSITORIES["nas"] = {
            "id": "nas",
            "name": "NAS",
            "type": "smb",
            "path": str(self.root / "nas"),
            "metadata": {"server": "nas.example", "share": "backups", "username": "svc"},
        }

        self.assertEqual(repository_records.normalize_repository_record(REPOSITORIES["nas"])["server"], "nas.example")
        self.asked.assert_not_called()


class _SmbClient:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.commands: list[list[str]] = []
        self.auth: list[tuple[str, int]] = []
        self.corrupt = False
        self.keep = False
        self.lose = False
        self.status = ""

    def __call__(self, argv, **_kwargs):
        self.commands.append(list(argv))
        auth = Path(argv[argv.index("-A") + 1])
        self.auth.append((auth.read_text(), stat.S_IMODE(auth.stat().st_mode)))
        if self.status:
            return subprocess.CompletedProcess(argv, 1, stdout=self.status, stderr="")
        for step in argv[argv.index("-c") + 1].split("; "):
            verb, local, *remote = [part.strip('"') for part in step.split(" ")]
            if verb == "put" and not self.lose:
                (self.folder / remote[0]).write_text(Path(local).read_text())
            elif verb == "get":
                Path(remote[0]).write_text((self.folder / local).read_text() + ("x" if self.corrupt else ""))
            elif verb == "del" and not self.keep:
                (self.folder / local).unlink()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


class CheckTests(_SharesCase):
    def setUp(self) -> None:
        super().setUp()
        self.share()
        self.serve()
        self.smbclient = _SmbClient(self.folder)
        run = patch.object(repository_shares.subprocess, "run", side_effect=self.smbclient)
        run.start()
        self.addCleanup(run.stop)
        which = patch.object(repository_shares.shutil, "which", return_value="/usr/bin/smbclient")
        which.start()
        self.addCleanup(which.stop)

    def check(self) -> dict:
        return repository_shares.check_share(self.stored())

    def test_a_working_share_passes_write_read_and_delete_with_its_own_account(self) -> None:
        result = self.check()

        metadata = self.stored()["metadata"]
        self.assertTrue(result["checked"])
        self.assertIn("write, read back and delete passed", result["message"])
        self.assertEqual(self.smbclient.commands[0][1], f"//{repository_shares.share_server()}/{metadata['share']}")
        password = credential_encryption.decrypt_secret(metadata["password"])
        self.assertEqual(self.smbclient.auth[0], (f"username={metadata['username']}\npassword={password}\n", 0o600))
        self.assertNotIn(password, " ".join(self.smbclient.commands[0]))
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertFalse(Path(self.smbclient.commands[0][self.smbclient.commands[0].index("-A") + 1]).exists())

    def test_each_failure_is_named(self) -> None:
        cases = {
            "status": ("NT_STATUS_LOGON_FAILURE\n", "NT_STATUS_LOGON_FAILURE"),
            "corrupt": (True, "differs from the one written"),
            "lose": (True, "did not appear in"),
            "keep": (True, "is still in"),
        }
        for attribute, (value, text) in cases.items():
            with self.subTest(attribute):
                for name in cases:
                    setattr(self.smbclient, name, "" if name == "status" else False)
                for leftover in self.folder.iterdir():
                    leftover.unlink()
                setattr(self.smbclient, attribute, value)
                error = self.refused(self.check)
                self.assertEqual((error.status_code, error.code), (409, "repository_share_check_failed"))
                self.assertIn(text, error.message)

    def test_a_folder_that_changed_hands_is_named_with_its_owner_and_the_fix(self) -> None:
        self.smbclient.status = "NT_STATUS_ACCESS_DENIED opening remote file \\abr-share-check-1-a.txt\n"
        with (
            patch.object(repository_shares, "_owner_of", return_value="root"),
            patch.object(repository_shares, "service_account", return_value="altastor-backup"),
        ):
            error = self.refused(self.check)

        self.assertEqual((error.status_code, error.code), (409, "repository_share_check_failed"))
        self.assertIn(f"{self.folder} belongs to root, not to altastor-backup", error.message)
        self.assertIn(f"chown -R altastor-backup {self.folder}", error.message)
        self.assertIn("NT_STATUS_ACCESS_DENIED", error.message)

    def test_a_folder_of_the_service_account_keeps_the_plain_failure(self) -> None:
        self.smbclient.status = "NT_STATUS_ACCESS_DENIED opening remote file \\abr-share-check-1-a.txt\n"

        error = self.refused(self.check)

        self.assertNotIn("belongs to", error.message)
        self.assertIn("NT_STATUS_ACCESS_DENIED", error.message)

    def test_an_smbd_that_does_not_answer_is_named(self) -> None:
        self.smbclient.status = "do_connect: Connection to 192.0.2.5 failed (Error NT_STATUS_CONNECTION_REFUSED)\n"

        error = self.refused(self.check)

        self.assertEqual(error.status_code, 409)
        self.assertIn("Samba (smbd) on this server does not answer", error.message)

    def test_an_account_samba_refuses_is_named(self) -> None:
        self.smbclient.status = "tree connect failed: NT_STATUS_ACCESS_DENIED\n"

        error = self.refused(self.check)

        self.assertIn(f"refuses the share's account {self.stored()['metadata']['username']}", error.message)

    def test_a_lost_include_line_is_named_without_running_smbclient(self) -> None:
        self.lose_include()

        error = self.refused(self.check)

        self.assertEqual((error.status_code, error.code), (409, "repository_share_check_failed"))
        self.assertIn("Samba no longer serves", error.message)
        self.assertIn(f"smb.conf no longer includes {os.environ[repository_shares.SHARES_CONF_ENV]}", error.message)
        self.assertEqual(self.smbclient.commands, [])

    def test_a_share_missing_from_the_shares_file_is_named(self) -> None:
        Path(os.environ[repository_shares.SHARES_CONF_ENV]).write_text("")

        error = self.refused(self.check)

        self.assertIn(f"has no share {self.stored()['metadata']['share']}", error.message)
        self.assertEqual(self.smbclient.commands, [])

    def test_a_share_on_a_folder_with_a_samba_macro_is_refused_without_running_smbclient(self) -> None:
        macro = self.root / "repo-%m"
        macro.mkdir()
        REPOSITORIES[self.repository["id"]] = {**self.stored(), "path": str(macro)}

        error = self.refused(self.check)

        self.assertEqual((error.status_code, error.code), (409, "repository_share_check_failed"))
        self.assertIn("holds %, which Samba reads as a macro", error.message)
        self.assertEqual(self.smbclient.commands, [])

    def test_a_share_samba_does_not_have_is_not_blamed_on_the_account(self) -> None:
        self.smbclient.status = "tree connect failed: NT_STATUS_BAD_NETWORK_NAME\n"

        error = self.refused(self.check)

        self.assertIn(f"does not serve the share {self.stored()['metadata']['share']}", error.message)
        self.assertNotIn("account", error.message)

    def test_a_repository_that_is_not_shared_or_a_missing_smbclient_is_refused(self) -> None:
        self.unshare()
        self.assertEqual(self.refused(self.check).code, "repository_not_shared")

        self.share()
        with patch.object(repository_shares.shutil, "which", return_value=None):
            self.assertEqual(self.refused(self.check).code, "smbclient_missing")

    def test_an_smbclient_that_cannot_run_is_named(self) -> None:
        with patch.object(repository_shares.subprocess, "run", side_effect=subprocess.TimeoutExpired(["smbclient"], 60)):
            error = self.refused(self.check)
        self.assertEqual(error.status_code, 409)
        self.assertIn("smbclient could not be run", error.message)


class SambaServingTests(_SharesCase):
    def setUp(self) -> None:
        super().setUp()
        self.share()
        self.serve()

    def test_verify_names_a_lost_include_line(self) -> None:
        self.lose_include()

        check = share_mount.share_mount_check(self.stored(), samba=True)

        self.assertEqual(check["status"], "failed")
        self.assertIn("smb.conf no longer includes", check["message"])

    def test_verify_of_a_share_samba_serves_is_ok_as_before(self) -> None:
        check = share_mount.share_mount_check(self.stored(), samba=True)

        self.assertEqual((check["status"], check["message"]), ("ok", "The share is this backup server's own share of the folder"))

    def test_a_lost_line_does_not_make_the_repository_unavailable_to_the_server(self) -> None:
        self.lose_include()

        self.assertEqual(share_mount.share_mount_check(self.stored())["status"], "ok")
        self.assertIsNone(share_mount.unmounted_share_message(self.stored()))

    def test_an_unreadable_smb_conf_is_not_reported_as_lost(self) -> None:
        self.smb_conf.unlink()

        self.assertIsNone(repository_shares.include_problem())

    def test_a_share_made_on_a_folder_with_a_samba_macro_is_named_by_verify_and_check(self) -> None:
        macro = self.root / "repo-%U"
        macro.mkdir()
        record = {**self.stored(), "path": str(macro)}
        REPOSITORIES[self.repository["id"]] = record

        check = share_mount.share_mount_check(record, samba=True)

        self.assertEqual(check["status"], "failed")
        self.assertIn("the folder name holds %, which Samba reads as a macro", check["message"])
        self.assertIn("abr repo share del", check["message"])

    def test_a_share_made_on_a_folder_with_two_spaces_in_a_row_is_named_by_verify_and_check(self) -> None:
        spaced = self.root / "repo  1"
        spaced.mkdir()
        record = {**self.stored(), "path": str(spaced)}
        REPOSITORIES[self.repository["id"]] = record

        check = share_mount.share_mount_check(record, samba=True)

        self.assertEqual(check["status"], "failed")
        self.assertIn("two spaces in a row, which Samba reads as one", check["message"])
        self.assertIn("abr repo share del", check["message"])

    def test_a_repository_that_is_not_shared_has_no_samba_problem(self) -> None:
        self.unshare()
        self.lose_include()

        self.assertIsNone(repository_shares.samba_serving_problem(self.stored()))


class _BrokerProcess:
    def __init__(self, path: Path, operations, *, service_user: str | None = None) -> None:
        self.service_user = service_user or current_user()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(8)
        self.operations = operations
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        self.listener.settimeout(0.1)
        while not self.stopped.is_set():
            try:
                connection, _address = self.listener.accept()
            except TimeoutError:
                continue
            with connection, redirect_stderr(io.StringIO()):
                broker_core.serve(self.operations, service_user=self.service_user, connection=connection)

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(timeout=5)
        self.listener.close()


class EndToEndTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        self.system, folder = make_system()
        self.addCleanup(folder.cleanup)
        socket_path = self.root / "shares.sock"
        broker = _BrokerProcess(socket_path, shares_broker.operations(self.system.samba()))
        self.addCleanup(broker.close)
        environment = patch.dict("os.environ", {repository_shares.SOCKET_ENV: str(socket_path), repository_shares.SHARES_CONF_ENV: str(self.system.shares_conf)})
        environment.start()
        self.addCleanup(environment.stop)

    def test_a_share_left_behind_by_a_server_that_stopped_is_cleared_through_the_real_broker(self) -> None:
        orphan = {"share": "abr-orphan01$", "user": "abr-smb-orphan01", "password": "B" * 40, "path": os.path.realpath(self.folder)}
        shares_broker.add_share(self.system.samba(), orphan)

        repository_shares.share_repository(self.stored())

        sections = shares_broker.parse_sections(self.system.shares_conf.read_text())
        self.assertEqual(list(sections), [self.stored()["metadata"]["share"]])
        self.assertNotIn("abr-smb-orphan01", self.system.accounts)

    def test_a_closed_share_comes_back_through_the_real_broker_with_the_same_account_and_password(self) -> None:
        repository_shares.share_repository(self.stored())
        metadata = self.stored()["metadata"]
        with patch.object(shares_broker.os, "geteuid", return_value=0), redirect_stdout(io.StringIO()):
            self.assertEqual(shares_broker.close_from_command_line(self.system.samba()), shares_broker.CLOSED)
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertNotIn(metadata["username"], self.system.accounts)
        self.assertNotIn(metadata["username"], self.system.samba_accounts)

        outcome = repository_shares.restore_shares()

        self.assertEqual(outcome["restored"], ["Local-Repo-1"])
        self.assertIn(metadata["share"], shares_broker.parse_sections(self.system.shares_conf.read_text()))
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT + f"include = {self.system.shares_conf}\n")
        self.assertEqual(self.system.accounts[metadata["username"]], shares_broker.ACCOUNT_COMMENT)
        self.assertEqual(self.system.samba_accounts[metadata["username"]], credential_encryption.decrypt_secret(metadata["password"]))

    def test_an_account_samba_lost_is_made_again_with_the_stored_password(self) -> None:
        repository_shares.share_repository(self.stored())
        metadata = self.stored()["metadata"]
        with patch.object(shares_broker.os, "geteuid", return_value=0), redirect_stdout(io.StringIO()):
            shares_broker.close_from_command_line(self.system.samba())
        self.system.samba_accounts.clear()
        self.system.accounts.clear()

        repository_shares.restore_shares()

        self.assertEqual(self.system.accounts[metadata["username"]], shares_broker.ACCOUNT_COMMENT)
        self.assertEqual(self.system.samba_accounts[metadata["username"]], credential_encryption.decrypt_secret(metadata["password"]))

    def test_a_share_goes_from_the_server_through_the_socket_to_samba_and_back_out(self) -> None:
        repository_shares.share_repository(self.stored())

        metadata = self.stored()["metadata"]
        sections = shares_broker.parse_sections(self.system.shares_conf.read_text())
        self.assertEqual(sections[metadata["share"]]["path"], os.path.realpath(self.folder))
        self.assertEqual(sections[metadata["share"]]["valid users"], metadata["username"])
        self.assertEqual(self.system.samba_accounts[metadata["username"]], credential_encryption.decrypt_secret(metadata["password"]))

        repository_shares.unshare_repository(self.stored())

        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertFalse(self.system.shares_conf.exists())
        self.assertEqual((self.system.accounts, self.system.samba_accounts), ({}, {}))

    def test_a_samba_refusal_reaches_the_api_with_its_reason(self) -> None:
        self.system.running = False

        with self.assertRaises(ApiError) as caught:
            repository_shares.share_repository(self.stored())

        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "repository_share_refused"))
        self.assertIn("smbd is not running", caught.exception.message)
        self.assertEqual(self.stored()["type"], "local")

    def test_a_server_that_is_not_the_brokers_service_user_is_refused(self) -> None:
        if os.getuid() == 0:
            self.skipTest("root is always let in")
        other = self.root / "elsewhere.sock"
        broker = _BrokerProcess(other, shares_broker.operations(self.system.samba()), service_user="abr-nobody-here")
        self.addCleanup(broker.close)

        with patch.dict("os.environ", {repository_shares.SOCKET_ENV: str(other)}), self.assertRaises(ApiError) as caught:
            repository_shares.share_repository(self.stored())

        self.assertEqual((caught.exception.status_code, caught.exception.code), (503, "repository_share_unavailable"))
        self.assertIn("refused this server", caught.exception.message)
        self.assertFalse(self.system.shares_conf.exists())


class ShareApiTests(RbacApiCase):
    def setUp(self) -> None:
        super().setUp()
        REPOSITORIES.clear()
        self.addCleanup(REPOSITORIES.clear)
        folder = tempfile.TemporaryDirectory(prefix="abr-share-api-")
        self.addCleanup(folder.cleanup)
        key = patch.dict(
            "os.environ",
            {credential_encryption.KEY_FILE_ENV: str(Path(folder.name) / "credentials.key"), repository_shares.SHARES_CONF_ENV: str(Path(folder.name) / "no-shares.conf")},
        )
        key.start()
        self.addCleanup(key.stop)
        credential_encryption.reset_cipher()
        self.addCleanup(credential_encryption.reset_cipher)
        path = Path(folder.name) / "repo1"
        path.mkdir()
        self.repository = repository_admin.create_repository_record({"name": "Local-Repo-1", "type": "local", "path": str(path)})
        self.broker = _Broker()
        call = patch.object(repository_shares.broker_client, "call", side_effect=self.broker)
        call.start()
        self.addCleanup(call.stop)

    def url(self, suffix: str = "") -> str:
        return f"/api/v1/repositories/{self.repository['id']}/share{suffix}"

    def test_shares_are_listed_and_the_list_is_not_taken_for_a_repository_id(self) -> None:
        response = self.client.get("/api/v1/repositories/shares", headers=self.headers(rbac.AUDITOR))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["name"] for item in response.json()["items"]], ["Local-Repo-1"])

    def test_add_and_del_need_repository_edit(self) -> None:
        denied = self.client.post(self.url(), headers=self.headers(rbac.AUDITOR))
        self.assertEqual((denied.status_code, denied.json()["error"]["code"]), (403, "permission_denied"))

        added = self.client.post(self.url(), headers=self.headers(rbac.BACKUP_ADMINISTRATOR))
        self.assertEqual(added.status_code, 200, added.text)
        self.assertTrue(added.json()["shared"])
        self.assertRegex(added.json()["share"], SHARE_NAME)
        self.assertNotIn(self.broker.calls[0][1]["password"], added.text)
        self.assertNotIn("password", added.json())

        self.assertEqual(self.client.delete(self.url(), headers=self.headers(rbac.RESTORE_OPERATOR)).status_code, 403)
        removed = self.client.delete(self.url(), headers=self.headers(rbac.BACKUP_ADMINISTRATOR))
        self.assertEqual((removed.status_code, removed.json()["shared"]), (200, False))
        self.assertEqual([operation for operation, _ in self.broker.calls], ["add-share", "remove-share"])

    def test_check_needs_repository_verify_and_answers_with_its_code(self) -> None:
        self.assertEqual(self.client.post(self.url("/check"), headers=self.headers(rbac.AUDITOR)).status_code, 403)

        response = self.client.post(self.url("/check"), headers=self.headers(rbac.ADMINISTRATOR))

        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "repository_not_shared"))

    def test_an_unknown_repository_is_not_found(self) -> None:
        response = self.client.post("/api/v1/repositories/missing/share", headers=self.headers(rbac.ADMINISTRATOR))

        self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "repository_not_found"))

    def test_the_broker_being_away_answers_503_and_is_audited_as_failed(self) -> None:
        self.broker.error = broker_client.BrokerUnavailable("nothing listens on /run/altastor-backup-shares.sock")

        response = self.client.post(self.url(), headers=self.headers(rbac.ADMINISTRATOR))

        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "repository_share_unavailable"))
        [record] = self.audit(function_id="repository.edit")
        self.assertEqual(record["result"], "failed")

    def test_the_share_routes_carry_their_functions(self) -> None:
        from python.srv.api import repositories

        functions = {
            (route.path, method): route.openapi_extra.get("x-function-id")
            for route in repositories.router.routes
            for method in route.methods
            if "share" in route.path
        }

        self.assertEqual(
            functions,
            {
                ("/api/v1/repositories/shares", "GET"): "repository.view",
                ("/api/v1/repositories/{repository_id}/share", "POST"): "repository.edit",
                ("/api/v1/repositories/{repository_id}/share", "DELETE"): "repository.edit",
                ("/api/v1/repositories/{repository_id}/share/check", "POST"): "repository.verify",
                ("/api/v1/repositories/{repository_id}/share/protection", "PUT"): "repository.edit",
            },
        )

    def test_every_refusal_of_protection_is_one_its_api_description_lists(self) -> None:
        documented = self.client.app.openapi()["paths"]["/api/v1/repositories/{repository_id}/share/protection"]["put"]["responses"]
        headers = self.headers(rbac.ADMINISTRATOR)

        def put(repository_id: str, body: object) -> tuple[int, dict]:
            response = self.client.put(f"/api/v1/repositories/{repository_id}/share/protection", json=body, headers=headers)
            return response.status_code, response.json()["error"]

        answers = [put("missing", {"protected": True})]
        answers += [put(self.repository["id"], {"protected": protected}) for protected in (True, False)]
        answers += [put(self.repository["id"], {"protected": "maybe"}), put(self.repository["id"], None)]
        self.assertEqual(self.client.post(self.url(), headers=headers).status_code, 200)
        TASKS["t-1"] = {"id": "t-1", "status": "running", "parameters": {"repository_id": self.repository["id"]}}
        self.addCleanup(TASKS.pop, "t-1", None)
        answers += [put(self.repository["id"], {"protected": protected}) for protected in (True, False)]

        self.assertEqual(
            [(status, error["code"]) for status, error in answers],
            [
                (404, "repository_not_found"),
                (409, "repository_not_shared"),
                (409, "repository_not_shared"),
                (422, "validation_error"),
                (422, "validation_error"),
                (409, "repository_share_busy"),
                (409, "repository_share_busy"),
            ],
        )
        for status, error in answers:
            with self.subTest(code=error["code"]):
                answer = documented[str(status)]
                self.assertIn(error["code"], answer["description"])
                self.assertIn(error["code"], answer["content"]["application/json"]["examples"])
        self.assertEqual(answers[-1][1]["details"], {"sessions": ["t-1"]})


if __name__ == "__main__":
    unittest.main()
