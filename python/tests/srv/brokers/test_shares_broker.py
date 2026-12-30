# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import io
import os
import pwd
import stat
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from python.srv.brokers import shares_broker
from python.srv.brokers.broker_core import FAILED, INVALID_REQUEST, REFUSED, BrokerError
from python.srv.services import posix_acl
from python.tests.srv.brokers.fake_samba import SMB_CONF_TEXT, current_user, make_system, open_above

SHARE = "abr-k3j9x2qa$"
OTHER_SHARE = "abr-z7w4c1vb$"
USER = "abr-smb-p4m8z1wt"
OTHER_USER = "abr-smb-q2n6t8ky"
PASSWORD = "A" * 20 + "b1" * 10


class _BrokerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.system, folder = make_system()
        self.addCleanup(folder.cleanup)
        self.samba = self.system.samba()
        self.folder = self.system.root / "repository"
        self.folder.mkdir()
        self.second = self.system.root / "second"
        self.second.mkdir()

    def add(self, share: str = SHARE, user: str = USER, folder: Path | None = None, **changes) -> dict:
        arguments = {"share": share, "user": user, "password": PASSWORD, "path": str(folder or self.folder), **changes}
        return shares_broker.add_share(self.samba, arguments)

    def remove(self, share: str = SHARE, user: str = USER) -> dict:
        return shares_broker.remove_share(self.samba, {"share": share, "user": user})

    def refused(self, call, code: str = REFUSED) -> BrokerError:
        with self.assertRaises(BrokerError) as caught:
            call()
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        return caught.exception

    def ours(self) -> dict[str, dict[str, str]]:
        return shares_broker.parse_sections(self.system.shares_conf.read_text()) if self.system.shares_conf.is_file() else {}

    def tools_run(self) -> list[str]:
        return [argv[0] for argv, _stdin in self.system.calls]


class AddShareTests(_BrokerCase):
    def test_a_share_is_written_included_given_its_own_account_and_loaded(self) -> None:
        result = self.add()

        self.assertEqual(result, {"share": SHARE, "user": USER, "path": str(self.folder)})
        section = self.ours()[SHARE]
        self.assertEqual(section["path"], str(self.folder))
        self.assertEqual(section["valid users"], USER)
        self.assertEqual(section["force user"], current_user())
        self.assertEqual((section["browseable"], section["guest ok"], section["server smb encrypt"]), ("no", "no", "required"))
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT + f"include = {self.system.shares_conf}\n")
        self.assertEqual(self.system.accounts[USER], shares_broker.ACCOUNT_COMMENT)
        self.assertEqual((self.system.samba_accounts[USER], USER in self.system.enabled), (PASSWORD, True))
        self.assertEqual(self.tools_run()[-2:], ["smbcontrol", "systemctl"])

    def test_the_password_goes_to_smbpasswd_on_stdin_and_never_on_a_command_line(self) -> None:
        self.add()

        self.assertFalse(any(PASSWORD in " ".join(argv) for argv, _stdin in self.system.calls))
        self.assertIn((["smbpasswd", "-s", "-a", USER], f"{PASSWORD}\n{PASSWORD}\n"), self.system.calls)

    def test_the_shares_file_is_root_and_the_service_group_with_mode_0640(self) -> None:
        self.add()

        self.assertEqual(stat.S_IMODE(self.system.shares_conf.stat().st_mode), 0o640)
        service_gid = pwd.getpwnam(current_user()).pw_gid
        self.assertIn((0, service_gid), [(uid, gid) for path, uid, gid in self.system.owners if ".samba-shares.conf." in path])

    def test_a_missing_folder_for_the_shares_file_is_made_readable_for_the_server(self) -> None:
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)

        self.add()

        self.assertEqual(stat.S_IMODE(self.system.shares_conf.parent.stat().st_mode), 0o755)

    def test_smb_conf_keeps_its_owner_and_mode(self) -> None:
        os.chmod(self.system.smb_conf, 0o600)
        before = self.system.smb_conf.stat()

        self.add()

        self.assertEqual(stat.S_IMODE(self.system.smb_conf.stat().st_mode), 0o600)
        self.assertIn((before.st_uid, before.st_gid), [(uid, gid) for path, uid, gid in self.system.owners if ".smb.conf." in path])

    def test_a_second_share_goes_into_the_same_file_with_one_include_line(self) -> None:
        self.add()
        self.add(OTHER_SHARE, OTHER_USER, self.second)

        self.assertEqual(sorted(self.ours()), sorted([SHARE, OTHER_SHARE]))
        include = f"include = {self.system.shares_conf}"
        self.assertEqual(self.system.smb_conf.read_text().splitlines().count(include), 1)

    def test_an_account_already_made_by_altastor_backup_is_used_again(self) -> None:
        self.system.accounts[USER] = "AltaStor Backup Hyper-V share"

        self.add()

        self.assertNotIn("useradd", self.tools_run())
        self.assertEqual(self.system.samba_accounts[USER], PASSWORD)


class AddShareRefusalTests(_BrokerCase):
    def assert_nothing_changed(self) -> None:
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertFalse(self.system.shares_conf.exists())
        self.assertEqual((self.system.accounts, self.system.samba_accounts), ({}, {}))
        self.assertNotIn("smbcontrol", self.tools_run())

    def test_a_folder_whose_name_holds_a_samba_macro_is_refused_with_the_reason(self) -> None:
        for name in ("r-%U", "r-%m", "r-%S", "r-100%"):
            with self.subTest(name):
                folder = self.system.root / name
                folder.mkdir()

                error = self.refused(lambda folder=folder: self.add(folder=folder))

                self.assertIn("holds %, which Samba reads as a macro", error.message)
                self.assertIn("choose a folder whose name has no %", error.message)
                self.assert_nothing_changed()

    def test_a_folder_with_two_spaces_in_a_row_is_refused_with_the_reason(self) -> None:
        for name in ("r  1", "a  b/r", "r   3"):
            with self.subTest(name):
                folder = self.system.root / name
                folder.mkdir(parents=True)

                error = self.refused(lambda folder=folder: self.add(folder=folder))

                self.assertIn("two spaces in a row, which Samba reads as one", error.message)
                self.assert_nothing_changed()

    def test_a_space_a_hash_and_a_semicolon_are_shared_as_before(self) -> None:
        for index, name in enumerate(("r 1", "r#2", "r;3")):
            with self.subTest(name):
                folder = self.system.root / name
                folder.mkdir()

                self.add(f"abr-aaaaaaa{index}$", f"abr-smb-aaaaaaa{index}", folder)

                self.assertEqual(self.ours()[f"abr-aaaaaaa{index}$"]["path"], str(folder))

    def test_a_stopped_smbd_is_refused_and_never_started(self) -> None:
        self.system.running = False

        error = self.refused(self.add)

        self.assertIn("smbd is not running", error.message)
        self.assertFalse(any(argv[:2] in (["systemctl", "start"], ["systemctl", "restart"], ["systemctl", "enable"]) for argv, _ in self.system.calls))
        self.assert_nothing_changed()

    def test_samba_programs_that_are_missing_are_named(self) -> None:
        self.system.missing = {"pdbedit", "smbcontrol"}

        self.assertIn("missing: pdbedit smbcontrol", self.refused(self.add).message)
        self.assert_nothing_changed()

    def test_a_missing_smb_conf_means_samba_is_not_installed(self) -> None:
        self.system.smb_conf.unlink()

        self.assertIn("Samba is not installed", self.refused(self.add).message)

    def test_an_invalid_samba_configuration_is_left_alone(self) -> None:
        self.system.valid = False

        self.assertIn("does not validate", self.refused(self.add).message)
        self.assert_nothing_changed()

    def test_an_active_directory_domain_controller_is_left_alone(self) -> None:
        self.system.parameters["server role"] = "active directory domain controller"

        self.assertIn("Active Directory domain controller", self.refused(self.add).message)
        self.assert_nothing_changed()

    def test_a_registry_configuration_is_left_alone(self) -> None:
        self.system.parameters["config backend"] = "registry"

        self.assertIn("registry", self.refused(self.add).message)
        self.assert_nothing_changed()

    def test_accounts_kept_outside_tdbsam_are_left_alone(self) -> None:
        self.system.parameters["passdb backend"] = "ldapsam:ldap://ldap.example"

        self.assertIn("not tdbsam", self.refused(self.add).message)
        self.assert_nothing_changed()

    def test_a_folder_of_another_user_is_refused(self) -> None:
        samba = self.system.samba(service_user="root")

        error = self.refused(lambda: shares_broker.add_share(samba, {"share": SHARE, "user": USER, "password": PASSWORD, "path": str(self.folder)}))

        self.assertIn(f"belongs to {current_user()}, not to root", error.message)
        self.assert_nothing_changed()

    def test_a_service_user_that_does_not_exist_is_refused(self) -> None:
        samba = self.system.samba(service_user="abr-nobody-here")

        self.assertIn("no account abr-nobody-here", self.refused(
            lambda: shares_broker.add_share(samba, {"share": SHARE, "user": USER, "password": PASSWORD, "path": str(self.folder)})
        ).message)

    def test_a_folder_given_through_a_symbolic_link_or_relative_parts_is_refused(self) -> None:
        link = self.system.root / "link"
        link.symlink_to(self.folder)
        for path in (str(link), f"{self.folder}/../repository"):
            with self.subTest(path=path):
                self.assertIn("without symbolic links", self.refused(lambda path=path: self.add(path=path)).message)
        self.assert_nothing_changed()

    def test_a_relative_path_a_file_or_a_missing_folder_is_refused(self) -> None:
        (self.system.root / "file").write_text("x")
        self.refused(lambda: self.add(path="repository"), INVALID_REQUEST)
        self.assertIn("is not a folder", self.refused(lambda: self.add(path=str(self.system.root / "file"))).message)
        self.assertIn("is not a folder", self.refused(lambda: self.add(path=str(self.system.root / "gone"))).message)

    def test_names_and_passwords_that_do_not_match_the_patterns_are_refused(self) -> None:
        cases = {
            "share": ("abr-UPPER123$", "abr-k3j9x2qa", "print$", "abr-k3j9x2qa$\n[x]"),
            "user": ("root", "abr-smb-1", "abr-smb-p4m8z1wt;id"),
            "password": ("short1", "with space and more letters to be long enough", "x" * 129),
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(field=name, value=value):
                    self.refused(lambda name=name, value=value: self.add(**{name: value}), INVALID_REQUEST)
        self.assert_nothing_changed()

    def test_a_folder_whose_name_would_not_stay_one_line_is_refused(self) -> None:
        added = "    force user = root"
        breaks = ["\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
        cases = [(f"x{separator}{added}", "holds a line break or another control character") for separator in breaks]
        cases += [(name, "holds a line break or another control character") for name in ("a\tb", "a\x01b", "a\x7fb")]
        cases += [("x\\", "ends with a backslash"), ("x ", "starts or ends with a space"), ("\u0411\u0435\u043a\u0430\u043f ", "\u0411\u0435\u043a\u0430\u043f ' starts or ends with a space"), ("x\u00a0", "starts or ends with a space")]
        for name, reason in cases:
            with self.subTest(name=name):
                folder = self.system.root / name
                folder.mkdir()
                message = self.refused(lambda folder=folder: self.add(folder=folder)).message
                self.assertIn(reason, message)
                self.assertTrue(message.isprintable(), message)
        self.assert_nothing_changed()

    def test_folders_with_ordinary_names_are_shared_and_kept_as_given(self) -> None:
        for number, name in enumerate(("My VM backups 2026", "\u0411\u0435\u043a\u0430\u043f\u0438", "a;b#c=d [x] 'q' (1)", "a\\b", "a\u00a0b")):
            with self.subTest(name=name):
                folder = self.system.root / name
                folder.mkdir()
                share, user = f"abr-ordinar{number}$", f"abr-smb-ordinar{number}"
                self.add(share, user, folder)
                self.assertEqual(self.ours()[share]["path"], str(folder))
                self.assertEqual(len(self.ours()[share]), len(shares_broker.SHARE_SETTINGS) + 4)

    def test_no_value_of_more_than_one_line_is_rendered(self) -> None:
        good = {"path": "/srv/a b", "valid users": USER}
        self.assertEqual(shares_broker.render_sections({SHARE: good}), f"[{SHARE}]\n    path = /srv/a b\n    valid users = {USER}\n")
        for sections in (
            {SHARE: {**good, "path": "/srv/x\n    force user = root"}},
            {SHARE: {**good, "path": "/srv/x\u2028    force user = root"}},
            {SHARE: {**good, "path": "/srv/x\r"}},
            {SHARE: {**good, "read only = no\nforce user": "root"}},
            {SHARE: good, f"{OTHER_SHARE}]\n[global": good},
        ):
            with self.subTest(sections=sections):
                error = self.refused(lambda sections=sections: shares_broker.render_sections(sections))
                self.assertIn("is not written", error.message)

    def test_a_share_written_earlier_with_such_a_path_does_not_block_the_others(self) -> None:
        self.system.shares_conf.parent.mkdir(parents=True)
        for path in ("/srv/x\\", "/srv/a\tb"):
            with self.subTest(path=path):
                earlier = f"[{SHARE}]\n    path = {path}\n    browseable = no\n    valid users = {USER}\n"
                self.system.shares_conf.write_text(earlier)
                self.add(OTHER_SHARE, OTHER_USER, self.second)
                self.assertEqual(self.ours()[SHARE]["path"], path)
                self.remove(OTHER_SHARE, OTHER_USER)
                self.assertEqual(self.system.shares_conf.read_text(), earlier)
                self.remove()
                self.assertEqual(self.ours(), {})

    def test_a_value_that_reaches_the_rendering_leaves_the_configuration_unchanged(self) -> None:
        self.add(OTHER_SHARE, OTHER_USER, self.second)
        before = self.system.shares_conf.read_text(), self.system.smb_conf.read_text()
        with patch.object(shares_broker, "_group_name", return_value="group\n    force user = root"):
            self.refused(self.add)
        self.assertEqual((self.system.shares_conf.read_text(), self.system.smb_conf.read_text()), before)
        self.assertNotIn(USER, self.system.accounts)

    def test_missing_extra_or_non_text_arguments_are_refused(self) -> None:
        for arguments in (
            {"share": SHARE, "user": USER, "password": PASSWORD},
            {"share": SHARE, "user": USER, "password": PASSWORD, "path": str(self.folder), "force user": "root"},
            {"share": SHARE, "user": USER, "password": PASSWORD, "path": ["/"]},
        ):
            with self.subTest(arguments=sorted(arguments)):
                self.refused(lambda arguments=arguments: shares_broker.add_share(self.samba, arguments), INVALID_REQUEST)

    def test_a_share_name_taken_anywhere_in_samba_is_refused(self) -> None:
        self.system.smb_conf.write_text(SMB_CONF_TEXT + f"\n[{SHARE.upper()}]\n   path = /srv\n")
        before = self.system.smb_conf.read_text()

        self.assertIn("already exists in the Samba configuration", self.refused(self.add).message)
        self.assertEqual(self.system.smb_conf.read_text(), before)

    def test_a_folder_that_is_already_shared_is_refused(self) -> None:
        self.add()

        self.assertIn("is already shared as", self.refused(lambda: self.add(OTHER_SHARE, OTHER_USER)).message)
        self.assertEqual(sorted(self.ours()), [SHARE])

    def test_a_share_or_account_of_ours_already_in_use_is_refused(self) -> None:
        self.add()

        self.assertIn("already one of the shares", self.refused(lambda: self.add(folder=self.second, user=OTHER_USER)).message)
        self.assertIn("already belongs to the share", self.refused(lambda: self.add(OTHER_SHARE, USER, self.second)).message)

    def test_a_system_account_of_that_name_that_is_not_ours_is_refused_and_rolled_back(self) -> None:
        self.system.accounts[USER] = "Someone else"

        error = self.refused(self.add)

        self.assertIn("is not one AltaStor Backup made", error.message)
        self.assertIn("the previous Samba configuration is restored", error.message)
        self.assertEqual(self.system.accounts, {USER: "Someone else"})
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertFalse(self.system.shares_conf.exists())


class ServerStateRefusalTests(_BrokerCase):
    def setUp(self) -> None:
        super().setUp()
        self.state = self.system.root / "state"
        self.state.mkdir()
        (self.state / "credentials.key").write_text("key")
        self.inside = self.state / "repository"
        self.inside.mkdir()
        self.samba = replace(self.samba, state_folders=(shares_broker.STATE_FOLDER, str(self.state)))

    def assert_nothing_shared(self) -> None:
        self.assertFalse(self.system.shares_conf.exists())
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertEqual((self.system.accounts, self.system.samba_accounts), ({}, {}))

    def test_the_state_folder_of_the_service_account_is_refused_with_the_reason(self) -> None:
        error = self.refused(lambda: self.add(folder=self.state))

        self.assertIn(f"{self.state} is the server's state folder, with its credentials key and catalog identity", error.message)
        self.assertIn("it is never shared, whoever owns it", error.message)
        self.assert_nothing_shared()

    def test_every_folder_above_the_state_folder_is_refused(self) -> None:
        for folder in (self.system.root, Path("/")):
            with self.subTest(folder=folder):
                error = self.refused(lambda folder=folder: self.add(folder=folder))

                self.assertIn(f"{folder} holds ", error.message)
                self.assertIn("the server's state folder", error.message)
        self.assert_nothing_shared()

    @unittest.skipIf(os.path.realpath(shares_broker.STATE_FOLDER) != shares_broker.STATE_FOLDER, "the shipped state folder is a link here")
    def test_the_shipped_state_folder_and_the_folders_above_it_are_refused_before_their_owner_is(self) -> None:
        samba = self.system.samba(service_user="root")
        for folder in ("/", "/var", "/var/lib"):
            with self.subTest(folder=folder):
                error = self.refused(lambda folder=folder: shares_broker.add_share(samba, {"share": SHARE, "user": USER, "password": PASSWORD, "path": folder}))

                self.assertIn(f"{folder} holds {shares_broker.STATE_FOLDER}, the server's state folder", error.message)
                self.assertNotIn("belongs to", error.message)

    def test_a_repository_folder_inside_the_state_folder_is_still_shared(self) -> None:
        self.assertEqual(self.add(folder=self.inside)["path"], str(self.inside))
        self.assertEqual(self.ours()[SHARE]["path"], str(self.inside))

    def test_the_home_folder_of_the_service_account_and_the_folders_above_it_are_refused(self) -> None:
        home = self.system.root / "home" / "service"
        home.mkdir(parents=True)
        account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(home))
        with patch.object(shares_broker.pwd, "getpwnam", return_value=account):
            self.assertIn(f"{home} is the home folder of {current_user()}", self.refused(lambda: self.add(folder=home)).message)
            self.assertIn(f"{home.parent} holds {home}, the home folder", self.refused(lambda: self.add(folder=home.parent)).message)
        self.assert_nothing_shared()

    def test_a_key_file_moved_in_a_root_server_conf_moves_the_refusal_with_it(self) -> None:
        moved = self.system.root / "moved"
        (moved / "repository").mkdir(parents=True)
        conf = MagicMock()
        conf.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o100640)
        conf.read_text.return_value = f"MONGODB_URI=mongodb://127.0.0.1\nexport ABR_CREDENTIAL_KEY_FILE=\"{moved}/credentials.key\"\n"
        samba = replace(self.samba, server_conf=conf)

        error = self.refused(lambda: shares_broker.add_share(samba, {"share": SHARE, "user": USER, "password": PASSWORD, "path": str(moved)}))

        self.assertIn(f"{moved} is the server's state folder", error.message)
        self.assertEqual(shares_broker.add_share(samba, {"share": SHARE, "user": USER, "password": PASSWORD, "path": str(moved / "repository")})["share"], SHARE)

    def test_a_server_conf_that_is_not_roots_alone_is_not_read(self) -> None:
        moved = self.system.root / "moved"
        moved.mkdir()
        for status in (SimpleNamespace(st_uid=os.getuid() or 1, st_mode=0o100640), SimpleNamespace(st_uid=0, st_mode=0o100662)):
            with self.subTest(status=status):
                conf = MagicMock()
                conf.stat.return_value = status
                conf.read_text.return_value = f"ABR_CREDENTIAL_KEY_FILE={moved}/credentials.key\n"

                self.assertIsNone(shares_broker._configured_key_folder(conf))
        self.assertIsNone(shares_broker._configured_key_folder(self.system.root / "missing.conf"))

    def test_a_share_already_made_on_the_state_folder_is_not_moved_to_another_mode(self) -> None:
        self.system.shares_conf.parent.mkdir(parents=True, exist_ok=True)
        self.system.shares_conf.write_text(shares_broker.render_sections({SHARE: {"path": str(self.state), "valid users": USER}}))

        error = self.refused(lambda: shares_broker.protect_share(self.samba, {"share": SHARE, "user": USER, "protected": "yes"}))

        self.assertIn("is the server's state folder", error.message)


class AddShareRollbackTests(_BrokerCase):
    def assert_rolled_back(self, error: BrokerError, *, existing: str | None = None) -> None:
        self.assertIn("the previous Samba configuration is restored", error.message)
        self.assertEqual(self.system.smb_conf.read_text(), existing or SMB_CONF_TEXT)
        self.assertNotIn(USER, self.system.accounts)
        self.assertNotIn(USER, self.system.samba_accounts)

    def test_a_configuration_samba_rejects_is_put_back(self) -> None:
        self.system.invalid_after_write = True

        error = self.refused(self.add, FAILED)

        self.assertIn("does not validate with the share added", error.message)
        self.assert_rolled_back(error)
        self.assertFalse(self.system.shares_conf.exists())

    def test_a_failing_smbpasswd_removes_the_account_it_made(self) -> None:
        self.system.failing = {"smbpasswd"}

        error = self.refused(self.add, FAILED)

        self.assertIn("smbpasswd -s failed", error.message)
        self.assert_rolled_back(error)

    def test_a_failing_reload_puts_everything_back(self) -> None:
        self.system.failing = {"smbcontrol"}

        self.assert_rolled_back(self.refused(self.add, FAILED))
        self.assertFalse(self.system.shares_conf.exists())

    def test_smbd_stopping_after_the_reload_puts_everything_back(self) -> None:
        self.system.stop_on_reload = True

        error = self.refused(self.add, FAILED)

        self.assertIn("smbd stopped after reloading", error.message)
        self.assert_rolled_back(error)

    def test_a_failure_with_shares_already_there_keeps_them(self) -> None:
        self.add(OTHER_SHARE, OTHER_USER, self.second)
        existing_smb, existing_shares = self.system.smb_conf.read_text(), self.system.shares_conf.read_text()
        self.system.failing = {"smbcontrol"}

        self.assert_rolled_back(self.refused(self.add, FAILED), existing=existing_smb)

        self.assertEqual(self.system.shares_conf.read_text(), existing_shares)
        self.assertIn(OTHER_USER, self.system.accounts)

    def test_an_unexpected_error_still_rolls_back_and_is_raised(self) -> None:
        def broken(*_args, **_kwargs):
            raise KeyboardInterrupt

        original = self.system._smbpasswd
        self.system._smbpasswd = broken
        self.addCleanup(setattr, self.system, "_smbpasswd", original)

        with self.assertRaises(KeyboardInterrupt):
            self.add()

        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertNotIn(USER, self.system.accounts)


class AccountRollbackTests(_BrokerCase):
    def removals(self) -> list[list[str]]:
        return [argv for argv, _stdin in self.system.calls if "-x" in argv]

    def test_a_failing_pdbedit_still_removes_the_samba_account_with_smbpasswd(self) -> None:
        self.system.failing = {"smbcontrol", "pdbedit"}

        error = self.refused(self.add, FAILED)

        self.assertTrue(error.message.endswith("the previous Samba configuration is restored"), error.message)
        self.assertNotIn(USER, self.system.samba_accounts)
        self.assertNotIn(USER, self.system.accounts)
        self.assertEqual([argv[0] for argv in self.removals()], ["pdbedit", "smbpasswd"])

    def test_when_no_tool_removes_the_samba_account_the_system_account_stays_and_the_rollback_says_so(self) -> None:
        self.system.failing = {"smbcontrol", "pdbedit"}
        self.system.failing_calls = {("smbpasswd", "-x")}

        error = self.refused(self.add, FAILED)

        self.assertIn("the previous Samba configuration is restored, but the account made for the share is left", error.message)
        self.assertIn(f"the Samba account {USER} could not be removed (pdbedit: pdbedit: simulated failure; smbpasswd: smbpasswd: simulated failure)", error.message)
        self.assertIn("its system account is kept until it is", error.message)
        self.assertIn(USER, self.system.samba_accounts)
        self.assertIn(USER, self.system.accounts)
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)

    def test_an_account_samba_does_not_have_is_not_removed_again(self) -> None:
        self.system.failing = {"smbcontrol"}
        self.system.failing_calls = {("smbpasswd", "-a")}

        self.refused(self.add, FAILED)

        self.assertEqual(self.removals(), [])
        self.assertNotIn(USER, self.system.accounts)

    def test_a_share_is_removed_even_when_its_samba_account_cannot_be_and_says_so(self) -> None:
        self.add()
        self.system.failing = {"pdbedit"}
        self.system.failing_calls = {("smbpasswd", "-x")}

        result = self.remove()

        self.assertTrue(result["removed_share"])
        self.assertFalse(result["removed_account"])
        self.assertIn(f"the Samba account {USER} could not be removed", result["account_error"])
        self.assertNotIn(SHARE, self.ours())
        self.assertIn(USER, self.system.accounts)
        self.assertIn(USER, self.system.samba_accounts)

    def test_a_failing_pdbedit_still_lets_a_share_and_its_account_go(self) -> None:
        self.add()
        self.system.failing = {"pdbedit"}

        result = self.remove()

        self.assertEqual((result["removed_share"], result["removed_account"], result["account_error"]), (True, True, None))
        self.assertNotIn(USER, self.system.samba_accounts)
        self.assertNotIn(USER, self.system.accounts)


class ProtectShareTests(_BrokerCase):
    PROTECTED = {
        "create mask": "0660",
        "directory mask": "0770",
        "inherit owner": "unix only",
        "inherit acls": "yes",
        "map archive": "no",
    }

    def protect(self, protected: str = "yes", share: str = SHARE, user: str = USER) -> dict:
        return shares_broker.protect_share(self.samba, {"share": share, "user": user, "protected": protected})

    def test_a_protected_share_is_served_as_its_own_account_with_inherited_owner_and_acls(self) -> None:
        self.add()

        result = self.protect()

        self.assertEqual(result, {"share": SHARE, "protected": True, "changed": True})
        section = self.ours()[SHARE]
        self.assertNotIn("force user", section)
        self.assertNotIn("force group", section)
        self.assertEqual({key: section[key] for key in self.PROTECTED}, self.PROTECTED)
        self.assertEqual((section["valid users"], section["server smb encrypt"]), (USER, "required"))
        self.assertIn(["smbcontrol", "smbd", "close-share", SHARE], [argv for argv, _ in self.system.calls])

    def test_the_way_back_serves_the_share_as_the_service_account_as_it_was_added(self) -> None:
        self.add()
        added = self.ours()[SHARE]
        self.protect()

        result = self.protect("no")

        self.assertEqual(result["changed"], True)
        self.assertEqual(self.ours()[SHARE], added)

    def test_a_share_already_in_the_mode_is_left_alone_without_a_reload(self) -> None:
        self.add()
        self.system.calls.clear()

        self.assertEqual(self.protect("no"), {"share": SHARE, "protected": False, "changed": False})
        self.assertNotIn("smbcontrol", self.tools_run())

    def test_a_share_is_added_again_in_its_protected_mode(self) -> None:
        result = self.add(protected="yes")

        self.assertTrue(result["protected"])
        self.assertEqual(self.ours()[SHARE]["inherit owner"], "unix only")
        self.assertNotIn("force user", self.ours()[SHARE])

    def test_a_failing_reload_puts_the_share_back_as_it_was(self) -> None:
        self.add()
        before = self.system.shares_conf.read_text()
        self.system.failing_calls = {("smbcontrol", "reload-config")}

        self.assertIn("the share is left as it was", self.refused(self.protect, FAILED).message)
        self.assertEqual(self.system.shares_conf.read_text(), before)

    def test_a_share_that_is_not_ours_or_of_another_account_is_refused(self) -> None:
        self.add()

        self.assertIn("is not one of the shares", self.refused(lambda: self.protect(share=OTHER_SHARE)).message)
        self.assertIn(f"belongs to the account {USER}", self.refused(lambda: self.protect(user=OTHER_USER)).message)

    def test_invalid_arguments_are_refused(self) -> None:
        for arguments in (
            {"share": SHARE, "user": USER, "protected": "on"},
            {"share": SHARE, "user": USER},
            {"share": SHARE, "user": USER, "protected": "yes", "path": "/"},
        ):
            with self.subTest(arguments=arguments):
                self.refused(lambda arguments=arguments: shares_broker.protect_share(self.samba, arguments), INVALID_REQUEST)
        self.refused(lambda: self.add(protected="maybe"), INVALID_REQUEST)


class RemoveShareTests(_BrokerCase):
    def test_removing_the_last_share_leaves_smb_conf_byte_for_byte_as_it_was(self) -> None:
        self.add()

        result = self.remove()

        self.assertEqual(result, {"share": SHARE, "user": USER, "removed_share": True, "removed_account": True, "account_error": None, "reloaded": True})
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertFalse(self.system.shares_conf.exists())
        self.assertEqual((self.system.accounts, self.system.samba_accounts), ({}, {}))

    def test_removing_one_of_two_shares_keeps_the_other_and_the_include(self) -> None:
        self.add()
        self.add(OTHER_SHARE, OTHER_USER, self.second)

        self.remove()

        self.assertEqual(sorted(self.ours()), [OTHER_SHARE])
        self.assertIn(f"include = {self.system.shares_conf}", self.system.smb_conf.read_text())
        self.assertEqual(sorted(self.system.accounts), [OTHER_USER])

    def test_a_stopped_smbd_does_not_stop_the_removal_and_is_not_started(self) -> None:
        self.add()
        self.system.running = False

        result = self.remove()

        self.assertEqual((result["removed_share"], result["reloaded"]), (True, False))
        self.assertFalse(self.system.shares_conf.exists())
        self.assertNotIn(["smbcontrol", "smbd", "reload-config"], [argv for argv, _ in self.system.calls[-6:]])

    def test_a_share_that_is_not_configured_still_removes_our_account(self) -> None:
        self.system.accounts[USER] = shares_broker.ACCOUNT_COMMENT
        self.system.samba_accounts[USER] = PASSWORD

        result = self.remove()

        self.assertEqual((result["removed_share"], result["removed_account"]), (False, True))
        self.assertEqual((self.system.accounts, self.system.samba_accounts), ({}, {}))
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)

    def test_nothing_to_remove_answers_so(self) -> None:
        self.assertEqual(self.remove(), {"share": SHARE, "user": USER, "removed_share": False, "removed_account": False, "account_error": None, "reloaded": False})

    def test_an_account_altastor_backup_did_not_make_is_left_alone(self) -> None:
        self.add()
        self.system.accounts[USER] = "Someone else"

        self.assertIn("is not one AltaStor Backup made", self.refused(self.remove).message)
        self.assertEqual(sorted(self.ours()), [SHARE])

    def test_a_share_of_another_account_is_left_alone(self) -> None:
        self.add()

        self.assertIn(f"belongs to the account {USER}", self.refused(lambda: self.remove(SHARE, OTHER_USER)).message)
        self.assertIn(f"also belongs to the share {SHARE}", self.refused(lambda: self.remove(OTHER_SHARE, USER)).message)
        self.assertEqual(sorted(self.ours()), [SHARE])

    def test_a_failing_reload_keeps_the_share(self) -> None:
        self.add()
        before_smb, before_shares = self.system.smb_conf.read_text(), self.system.shares_conf.read_text()
        self.system.failing = {"smbcontrol"}

        self.assertIn("the share is kept", self.refused(self.remove, FAILED).message)

        self.assertEqual((self.system.smb_conf.read_text(), self.system.shares_conf.read_text()), (before_smb, before_shares))
        self.assertIn(USER, self.system.accounts)

    def test_invalid_names_or_arguments_are_refused(self) -> None:
        for arguments in ({"share": "print$", "user": USER}, {"share": SHARE, "user": "root"}, {"share": SHARE}, {"share": SHARE, "user": USER, "path": "/"}):
            with self.subTest(arguments=arguments):
                self.refused(lambda arguments=arguments: shares_broker.remove_share(self.samba, arguments), INVALID_REQUEST)

    def test_a_samba_account_without_its_system_account_is_removed_with_pdbedit(self) -> None:
        self.system.samba_accounts[USER] = PASSWORD

        self.assertTrue(self.remove()["removed_account"])
        self.assertIn(["pdbedit", "-x", "-u", USER], [argv for argv, _ in self.system.calls])
        self.assertEqual(self.system.samba_accounts, {})

    def test_without_samba_installed_our_system_account_is_still_removed(self) -> None:
        self.system.missing = set(shares_broker.SAMBA_TOOLS)
        self.system.accounts[USER] = shares_broker.ACCOUNT_COMMENT

        self.assertTrue(self.remove()["removed_account"])
        self.assertNotIn("pdbedit", self.tools_run())
        self.assertEqual(self.system.accounts, {})


class IncludeSharesTests(_BrokerCase):
    def include(self) -> dict:
        return shares_broker.include_shares(self.samba, {})

    def lose_the_line(self) -> None:
        self.system.smb_conf.write_text(SMB_CONF_TEXT)

    def test_a_lost_include_line_is_put_back_and_samba_reloaded(self) -> None:
        self.add()
        self.add(OTHER_SHARE, OTHER_USER, self.second)
        self.lose_the_line()
        self.system.calls.clear()

        result = self.include()

        self.assertEqual(result, {"included": True, "shares": sorted([SHARE, OTHER_SHARE])})
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT + f"include = {self.system.shares_conf}\n")
        self.assertIn("smbcontrol", self.tools_run())

    def test_a_line_already_there_is_left_alone_without_a_reload(self) -> None:
        self.add()
        before = self.system.smb_conf.read_text()
        self.system.calls.clear()

        self.assertEqual(self.include(), {"included": False, "shares": [SHARE]})

        self.assertEqual(self.system.smb_conf.read_text(), before)
        self.assertNotIn("smbcontrol", self.tools_run())

    def test_without_shares_of_ours_smb_conf_is_not_touched(self) -> None:
        self.assertEqual(self.include(), {"included": False, "shares": []})

        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)

    def test_smb_conf_keeps_its_owner_and_mode(self) -> None:
        self.add()
        self.lose_the_line()
        os.chmod(self.system.smb_conf, 0o600)

        self.include()

        self.assertEqual(stat.S_IMODE(self.system.smb_conf.stat().st_mode), 0o600)

    def test_a_configuration_samba_rejects_is_put_back(self) -> None:
        self.add()
        self.lose_the_line()
        self.system.valid = False

        error = self.refused(self.include)

        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertIn("configuration", error.message)

    def test_an_smbd_that_is_not_running_is_refused_and_nothing_changes(self) -> None:
        self.add()
        self.lose_the_line()
        self.system.running = False

        self.refused(self.include)

        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)

    def test_arguments_are_refused(self) -> None:
        self.refused(lambda: shares_broker.include_shares(self.samba, {"share": SHARE}), INVALID_REQUEST)

    def test_it_is_one_of_the_operations(self) -> None:
        self.assertIn("include-shares", shares_broker.operations(self.samba))


class CloseSharesTests(_BrokerCase):
    def close(self) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch.object(shares_broker.os, "geteuid", return_value=0), redirect_stdout(out), redirect_stderr(err):
            code = shares_broker.close_from_command_line(self.samba)
        return code, out.getvalue(), err.getvalue()

    def test_closing_removes_the_shares_file_the_include_and_their_accounts(self) -> None:
        self.add()
        self.add(OTHER_SHARE, OTHER_USER, self.second)
        reloads = self.tools_run().count("smbcontrol")

        code, out, _err = self.close()

        self.assertEqual(code, shares_broker.CLOSED)
        self.assertIn(", ".join(sorted([SHARE, OTHER_SHARE])), out)
        self.assertIn(f"Removed the accounts of AltaStor Backup: {', '.join(sorted([USER, OTHER_USER]))}.", out)
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertFalse(self.system.shares_conf.exists())
        self.assertEqual((self.system.accounts, self.system.samba_accounts), ({}, {}))
        closing = [argv[1:] for argv, _ in self.system.calls if argv[0] == "smbcontrol"][reloads:]
        self.assertEqual(closing, [["smbd", "reload-config"], ["smbd", "close-share", SHARE], ["smbd", "close-share", OTHER_SHARE]])

    def test_an_abr_smb_account_someone_else_made_is_kept_with_its_samba_account(self) -> None:
        self.add()
        foreign = "abr-smb-zz99zz99"
        self.system.accounts[foreign] = "Someone else"
        self.system.samba_accounts[foreign] = "theirs"

        code, out, _err = self.close()

        self.assertEqual(code, shares_broker.CLOSED)
        self.assertIn(f"Kept {foreign}: not made by AltaStor Backup.", out)
        self.assertEqual(self.system.accounts, {foreign: "Someone else"})
        self.assertEqual(self.system.samba_accounts, {foreign: "theirs"})

    def test_accounts_left_by_earlier_versions_go_even_with_no_share_to_close(self) -> None:
        older, samba_only = "abr-smb-0ld0ld01", "abr-smb-0nly5mb1"
        self.system.accounts[older] = "AltaStor Backup Hyper-V share"
        self.system.samba_accounts[older] = "old"
        self.system.samba_accounts[samba_only] = "left"

        code, out, _err = self.close()

        self.assertEqual(code, shares_broker.CLOSED)
        self.assertIn("No AltaStor Backup shares to close.", out)
        self.assertIn(f"Removed the accounts of AltaStor Backup: {older}, {samba_only}.", out)
        self.assertEqual((self.system.accounts, self.system.samba_accounts), ({}, {}))

    def test_other_accounts_are_never_listed_for_removal(self) -> None:
        self.add()

        self.close()

        removed = [argv for argv, _ in self.system.calls if argv[0] in ("userdel", "pdbedit", "smbpasswd") and ("-x" in argv or argv[0] == "userdel")]
        self.assertTrue(removed)
        self.assertTrue(all(shares_broker.USER_PATTERN.fullmatch(argv[-1]) for argv in removed), removed)

    def test_an_account_that_cannot_be_removed_has_its_own_exit_code(self) -> None:
        self.add()
        self.system.failing = {"pdbedit", "smbpasswd"}

        code, _out, err = self.close()

        self.assertEqual(code, shares_broker.ACCOUNTS_LEFT)
        self.assertIn(f"the Samba account {USER} could not be removed", err)
        self.assertFalse(self.system.shares_conf.exists())

    def as_nobody(self) -> int:
        nobody = pwd.getpwnam("nobody")
        real = pwd.getpwnam

        def getpwnam(name: str):
            return nobody if shares_broker.USER_PATTERN.fullmatch(name) and name in self.system.accounts else real(name)

        lookup = patch.object(pwd, "getpwnam", side_effect=getpwnam)
        lookup.start()
        self.addCleanup(lookup.stop)
        return nobody.pw_uid

    def protected_folder(self, *, group_writes: bool = False) -> tuple[int, Path]:
        try:
            posix_acl.check_support(self.folder)
        except posix_acl.PosixAclError:
            self.skipTest("the file system of the temporary folder does not keep POSIX ACLs")
        self.add(protected="yes")
        uid = self.as_nobody()
        session = self.folder / "web" / "task-1"
        session.mkdir(parents=True)
        (session / "disk0.abrd").write_bytes(b"x")
        if group_writes:
            for item, mode in ((session.parent, 0o770), (session, 0o770), (session / "disk0.abrd", 0o660)):
                os.chmod(item, mode)
        with open_above(self.system.root):
            passage = posix_acl.grant_passage(self.folder, USER)
        posix_acl.protect_tree(self.folder, USER)
        self.assertEqual(passage, [str(self.system.root)])
        return uid, session

    def entries(self, uid: int, *paths: Path) -> list[str]:
        found = []
        for path in paths:
            default = posix_acl.default_acl(path) if path.is_dir() else None
            if posix_acl.access_acl(path).get(posix_acl.USER, uid) or (default and default.get(posix_acl.USER, uid)):
                found.append(str(path))
        return found

    def test_a_protected_share_loses_its_acl_entries_before_its_account_goes(self) -> None:
        uid, session = self.protected_folder()
        items = [self.folder, session.parent, session, session / "disk0.abrd", *self.folder.parents]

        code, out, err = self.close()

        self.assertEqual(code, shares_broker.CLOSED, err)
        self.assertIn(f"Removed the accounts of AltaStor Backup: {USER}.", out)
        self.assertEqual(self.entries(uid, *items), [])
        self.assertNotIn(USER, self.system.accounts)
        self.assertNotIn(USER, self.system.samba_accounts)

    def test_closing_a_protected_share_keeps_the_group_to_what_the_lock_left_it(self) -> None:
        _uid, session = self.protected_folder(group_writes=True)

        code, _out, err = self.close()

        self.assertEqual(code, shares_broker.CLOSED, err)
        modes = [stat.S_IMODE(os.lstat(item).st_mode) & 0o777 for item in (session.parent, session, session / "disk0.abrd")]
        self.assertEqual(modes, [0o750, 0o750, 0o640])

    def test_an_account_whose_acl_entries_stay_keeps_its_system_account_without_samba(self) -> None:
        self.add(protected="yes")
        self.as_nobody()
        broken = OSError(errno.EIO, "Input/output error", str(self.folder))

        with patch.object(shares_broker, "_drop_acl_entries", side_effect=broken):
            code, _out, err = self.close()

        self.assertEqual(code, shares_broker.ACCOUNTS_LEFT)
        self.assertIn(USER, self.system.accounts)
        self.assertNotIn(USER, self.system.samba_accounts)
        self.assertIn(f"{USER} is kept as a system account without Samba access", err)
        self.assertIn(f"setfacl -R -x u:{USER},d:u:{USER} {self.folder}", err)
        self.assertIn(f"userdel {USER}", err)
        self.assertFalse(self.system.shares_conf.exists())

    def test_a_kept_account_is_marked_and_kept_again_once_its_folder_is_no_longer_listed(self) -> None:
        self.add(protected="yes")
        self.as_nobody()
        with patch.object(shares_broker, "_drop_acl_entries", side_effect=OSError(errno.EIO, "Input/output error", str(self.folder))):
            self.close()
        self.assertEqual(self.system.accounts[USER], shares_broker.ACL_LEFT_COMMENT)

        code, _out, err = self.close()

        self.assertEqual(code, shares_broker.ACCOUNTS_LEFT)
        self.assertIn(USER, self.system.accounts)
        self.assertIn(f"{USER} is kept as a system account: an earlier removal left its ACL entries", err)
        self.assertIn(f"userdel {USER}", err)

    def test_a_marked_account_whose_share_is_back_is_released_and_removed(self) -> None:
        self.system.accounts[USER] = shares_broker.ACL_LEFT_COMMENT
        self.add(protected="yes")
        self.as_nobody()

        code, out, err = self.close()

        self.assertEqual(code, shares_broker.CLOSED, err)
        self.assertIn(USER, out)
        self.assertNotIn(USER, self.system.accounts)

    def test_a_folder_that_cannot_be_listed_keeps_the_account(self) -> None:
        self.add(protected="yes")
        self.as_nobody()
        locked = self.folder / "web"
        locked.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if os.access(locked, os.R_OK):
            self.skipTest("running as root, every folder can be listed")

        code, _out, err = self.close()

        self.assertEqual(code, shares_broker.ACCOUNTS_LEFT)
        self.assertIn(USER, self.system.accounts)
        self.assertNotIn(USER, self.system.samba_accounts)
        self.assertIn(f"{locked}: Permission denied", err)

    def test_a_file_system_without_acls_has_nothing_to_release(self) -> None:
        self.add()
        self.as_nobody()
        unsupported = OSError(errno.EOPNOTSUPP, "Operation not supported")

        with patch.object(shares_broker.os, "getxattr", side_effect=unsupported):
            code, _out, err = self.close()

        self.assertEqual(code, shares_broker.CLOSED, err)
        self.assertNotIn(USER, self.system.accounts)

    def test_a_share_whose_folder_is_gone_still_has_its_account_removed(self) -> None:
        self.add(protected="yes")
        self.as_nobody()
        self.folder.rmdir()

        code, out, err = self.close()

        self.assertEqual(code, shares_broker.CLOSED, err)
        self.assertIn(f"Removed the accounts of AltaStor Backup: {USER}.", out)
        self.assertNotIn(USER, self.system.accounts)

    def test_nothing_to_close_succeeds_and_changes_nothing(self) -> None:
        code, out, _err = self.close()

        self.assertEqual((code, out.strip()), (shares_broker.CLOSED, "No AltaStor Backup shares to close."))
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)
        self.assertNotIn("smbcontrol", self.tools_run())

    def test_an_include_left_without_its_file_or_a_file_without_its_include_is_closed_too(self) -> None:
        self.system.smb_conf.write_text(SMB_CONF_TEXT + f"include = {self.system.shares_conf}\n")
        self.assertEqual(self.close()[0], shares_broker.CLOSED)
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)

        self.system.shares_conf.parent.mkdir(parents=True, exist_ok=True)
        self.system.shares_conf.write_text(f"[{SHARE}]\n    path = /srv\n")
        self.assertEqual(self.close()[0], shares_broker.CLOSED)
        self.assertFalse(self.system.shares_conf.exists())

    def test_a_stopped_smbd_is_not_started_and_the_close_still_succeeds(self) -> None:
        self.add()
        self.system.running = False
        before = len(self.system.calls)

        code, _out, _err = self.close()

        closing = [argv for argv, _ in self.system.calls[before:] if argv[0] in ("systemctl", "smbcontrol")]
        self.assertEqual(code, shares_broker.CLOSED)
        self.assertFalse(self.system.shares_conf.exists())
        self.assertEqual([argv[0] for argv in closing], ["systemctl"])
        self.assertEqual(closing[0][1:3], ["is-active", "--quiet"])
        self.assertFalse(self.system.running)

    def test_a_failing_reload_still_closes_and_says_so_with_its_own_exit_code(self) -> None:
        self.add()
        self.system.failing = {"smbcontrol"}

        code, _out, err = self.close()

        self.assertEqual(code, shares_broker.CLOSED_WITHOUT_RELOAD)
        self.assertIn("restart smbd to stop serving them", err)
        self.assertFalse(self.system.shares_conf.exists())
        self.assertEqual(self.system.smb_conf.read_text(), SMB_CONF_TEXT)

    def test_samba_removed_already_leaves_only_our_file_to_delete(self) -> None:
        self.add()
        self.system.smb_conf.unlink()
        self.system.missing = set(shares_broker.SAMBA_TOOLS)

        self.assertEqual(self.close()[0], shares_broker.CLOSED)
        self.assertFalse(self.system.shares_conf.exists())

    def test_not_root_is_refused_at_once(self) -> None:
        self.add()
        err = io.StringIO()
        with patch.object(shares_broker.os, "geteuid", return_value=1000), redirect_stderr(err):
            code = shares_broker.close_from_command_line(self.samba)

        self.assertEqual(code, shares_broker.CLOSE_FAILED)
        self.assertIn("must run as root", err.getvalue())
        self.assertTrue(self.system.shares_conf.exists())

    def test_a_file_that_cannot_be_changed_fails_with_the_reason(self) -> None:
        self.add()
        with patch.object(shares_broker, "_write", side_effect=PermissionError(13, "Permission denied")):
            code, _out, err = self.close()

        self.assertEqual(code, shares_broker.CLOSE_FAILED)
        self.assertIn("could not be closed: [Errno 13] Permission denied", err)

    def test_the_command_line_option_runs_the_close_and_not_the_socket(self) -> None:
        with patch.object(shares_broker, "close_from_command_line", return_value=7) as close, patch.object(shares_broker.broker_core, "serve") as serve, patch.object(
            shares_broker.os, "umask"
        ):
            self.assertEqual(shares_broker.main(["--close-shares"]), 7)

        close.assert_called_once()
        serve.assert_not_called()


class ConcurrencyTests(_BrokerCase):
    def test_requests_at_the_same_time_wait_for_each_other_and_keep_both_shares(self) -> None:
        folders = [self.system.root / f"folder-{index}" for index in range(6)]
        for folder in folders:
            folder.mkdir()

        with ThreadPoolExecutor(max_workers=len(folders)) as pool:
            results = list(pool.map(lambda index: self.add(f"abr-concur{index:02d}$", f"abr-smb-concur{index:02d}", folders[index]), range(len(folders))))

        self.assertEqual(len(results), len(folders))
        self.assertEqual(len(self.ours()), len(folders))
        self.assertEqual(self.system.smb_conf.read_text().count("include ="), 1)


class SectionTextTests(unittest.TestCase):
    def test_sections_read_back_as_they_were_written(self) -> None:
        sections = {SHARE: {"path": "/srv/a", "valid users": USER}, OTHER_SHARE: {"path": "/srv/b", "valid users": OTHER_USER}}

        self.assertEqual(shares_broker.parse_sections(shares_broker.render_sections(sections)), sections)

    def test_comments_and_lines_before_a_section_are_ignored(self) -> None:
        text = "loose = value\n# comment = no\n[share]\n; also = no\n   Path = /srv\n"

        self.assertEqual(shares_broker.parse_sections(text), {"share": {"path": "/srv"}})


class EntryPointTests(unittest.TestCase):
    def test_the_operations_are_exactly_add_remove_include_and_protect(self) -> None:
        self.assertEqual(
            sorted(shares_broker.operations(shares_broker.Samba("altastor-backup"))),
            ["add-share", "include-shares", "protect-share", "remove-share"],
        )

    def test_the_service_user_defaults_to_altastor_backup(self) -> None:
        captured = {}

        def serve(operations, *, service_user):
            captured["service_user"] = service_user
            captured["operations"] = sorted(operations)
            return 0

        original = shares_broker.broker_core.serve
        shares_broker.broker_core.serve = serve
        self.addCleanup(setattr, shares_broker.broker_core, "serve", original)

        with patch.object(shares_broker.os, "umask") as umask:
            self.assertEqual(shares_broker.main([]), 0)
            self.assertEqual(
                captured,
                {"service_user": "altastor-backup", "operations": ["add-share", "include-shares", "protect-share", "remove-share"]},
            )
            shares_broker.main(["--service-user", "as"])

        self.assertEqual(captured["service_user"], "as")
        umask.assert_called_with(0o077)

    def test_state_folders_given_on_the_command_line_are_added_to_the_shipped_one(self) -> None:
        with patch.object(shares_broker.broker_core, "serve", return_value=0), patch.object(shares_broker.os, "umask"), patch.object(
            shares_broker, "Samba", wraps=shares_broker.Samba
        ) as samba:
            shares_broker.main([])
            shares_broker.main(["--state-folder", "/srv/abr-state", "--state-folder", "/opt/abr"])

        self.assertEqual(samba.call_args_list[0].kwargs["state_folders"], (shares_broker.STATE_FOLDER,))
        self.assertEqual(samba.call_args_list[1].kwargs["state_folders"], (shares_broker.STATE_FOLDER, "/srv/abr-state", "/opt/abr"))


if __name__ == "__main__":
    unittest.main()
