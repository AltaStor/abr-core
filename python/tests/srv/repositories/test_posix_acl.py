# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import os
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.services import posix_acl
from python.srv.services.posix_acl import EXECUTE, MASK, READ, RWX, RX, USER, WRITE, PosixAclError, ProbeFailed
from python.tests.srv.brokers.fake_samba import open_above

SHARE = "nobody"
OTHER_UID = pwd.getpwnam("daemon").pw_uid


def _uid() -> int:
    return pwd.getpwnam(SHARE).pw_uid


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _keeps_acls(folder: Path) -> bool:
    try:
        posix_acl.check_support(folder)
    except PosixAclError:
        return False
    return True


class _AclCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="abr-posix-acl-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        if not _keeps_acls(self.base):
            self.skipTest("the file system of the temporary folder does not keep POSIX ACLs")
        self.root = self.base / "repository"
        self.chain = self.root / "web"
        self.session = self.chain / "task-1"
        for folder in (self.root, self.chain, self.session):
            folder.mkdir()
            os.chmod(folder, 0o750)

    def share_rights(self, path: Path, *, default: bool = False) -> int:
        acl = posix_acl.default_acl(path) if default else posix_acl.access_acl(path)
        return acl.rights_of(_uid())

    def write_as_samba(self, path: Path, *, folder: bool = False) -> None:
        """An item made in the session as Samba makes it, with its create or directory mask."""
        if folder:
            path.mkdir(mode=0o770)
        else:
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o660))


class AclFormTests(unittest.TestCase):
    def test_the_kernel_form_is_read_back_as_written(self) -> None:
        acl = posix_acl.Acl.of_mode(0o750).setting(USER, RX, 1009).setting(posix_acl.MASK, RX)

        self.assertEqual(posix_acl.Acl.parse(acl.blob()), acl)
        self.assertEqual(acl.text(), "u::rwx,u:1009:r-x,g::r-x,m::r-x,o::---")

    def test_a_named_entry_counts_only_within_the_mask(self) -> None:
        acl = posix_acl.Acl.of_mode(0o750).setting(USER, RWX, 1009).setting(posix_acl.MASK, READ)

        self.assertEqual(acl.rights_of(1009), READ)
        self.assertEqual(acl.rights_of(1010), 0)

    def test_something_else_than_an_acl_is_refused(self) -> None:
        with self.assertRaises(PosixAclError):
            posix_acl.Acl.parse(b"\x01\x00")


class SessionTests(_AclCase):
    def test_an_open_session_lets_the_share_account_write_into_it_and_into_what_is_made_there(self) -> None:
        posix_acl.open_session(self.session, SHARE)

        self.assertEqual(_mode(self.session), 0o2770)
        self.assertTrue(posix_acl.is_open(self.session, SHARE))
        self.assertEqual(self.share_rights(self.session, default=True), RWX)
        self.write_as_samba(self.session / "disk0.abrd")
        self.assertEqual(self.share_rights(self.session / "disk0.abrd") & WRITE, WRITE)

    def test_a_locked_session_keeps_read_for_the_share_account_and_the_modes_this_server_wants(self) -> None:
        posix_acl.open_session(self.session, SHARE)
        self.write_as_samba(self.session / "sub", folder=True)
        for name in ("disk0.abrd", "disk0.abri", "sub/part.bin"):
            self.write_as_samba(self.session / name)

        report = posix_acl.lock_session(self.session, SHARE)

        self.assertEqual((report.items, report.changed), (5, 5))
        self.assertFalse(posix_acl.is_open(self.session, SHARE))
        for folder in (self.session, self.session / "sub"):
            self.assertEqual((_mode(folder), self.share_rights(folder)), (0o2750, RX))
            self.assertEqual(self.share_rights(folder, default=True), RX)
        for name in ("disk0.abrd", "disk0.abri", "sub/part.bin"):
            self.assertEqual((_mode(self.session / name), self.share_rights(self.session / name)), (0o640, READ))

    def test_a_session_closed_before_its_manifest_passes_the_tools_check_and_locks_the_rest_later(self) -> None:
        posix_acl.open_session(self.session, SHARE)
        self.write_as_samba(self.session / "disk0.abrd")

        self.assertTrue(posix_acl.close_session(self.session, SHARE))

        self.assertEqual((_mode(self.session), self.share_rights(self.session)), (0o2750, RX))
        self.assertEqual(self.share_rights(self.session, default=True), RX)
        self.assertFalse(posix_acl.is_open(self.session, SHARE))
        (self.session / "manifest.abrm").write_bytes(b"x")
        self.assertEqual(self.share_rights(self.session / "manifest.abrm") & WRITE, 0)
        self.assertFalse(posix_acl.close_session(self.session, SHARE))
        report = posix_acl.lock_session(self.session, SHARE)
        self.assertEqual((report.items, report.changed), (3, 2))
        for name in ("disk0.abrd", "manifest.abrm"):
            self.assertEqual((_mode(self.session / name), self.share_rights(self.session / name)), (0o640, READ), name)

    def test_a_session_this_server_wrote_itself_ends_up_with_the_same_modes(self) -> None:
        for name, mode in (("disk0.abrd", 0o640), ("disk0.abri", 0o640), ("manifest.json", 0o644), ("manifest.abrm", 0o664)):
            (self.session / name).write_bytes(b"x")
            os.chmod(self.session / name, mode)

        posix_acl.lock_session(self.session, SHARE)

        self.assertEqual(_mode(self.session), 0o2750)
        self.assertEqual(posix_acl.access_acl(self.session).get(posix_acl.OTHER).perm, 0)
        self.assertEqual(posix_acl.default_acl(self.session).get(posix_acl.OTHER).perm, 0)
        for name in ("disk0.abrd", "disk0.abri", "manifest.json", "manifest.abrm"):
            self.assertEqual((_mode(self.session / name), self.share_rights(self.session / name)), (0o640, READ), name)
        self.assertEqual(posix_acl.lock_session(self.session, SHARE).changed, 0)

    def test_a_file_others_may_read_fails_the_read_back_by_name(self) -> None:
        (self.session / "manifest.json").write_bytes(b"x")
        os.chmod(self.session / "manifest.json", 0o644)
        with patch.object(posix_acl, "_set_read", return_value=False), self.assertRaises(PosixAclError) as raised:
            posix_acl.lock_session(self.session, SHARE)

        self.assertIn("manifest.json: its mode 0644 lets the group write or others in", str(raised.exception))

    def test_a_second_lock_changes_nothing(self) -> None:
        posix_acl.open_session(self.session, SHARE)
        self.write_as_samba(self.session / "disk0.abrd")
        posix_acl.lock_session(self.session, SHARE)

        self.assertEqual(posix_acl.lock_session(self.session, SHARE).changed, 0)

    def test_what_getfacl_shows_of_a_locked_file(self) -> None:
        if shutil.which("getfacl") is None:
            self.skipTest("getfacl is not installed")
        posix_acl.open_session(self.session, SHARE)
        self.write_as_samba(self.session / "disk0.abrd")
        posix_acl.lock_session(self.session, SHARE)

        shown = subprocess.run(
            ["getfacl", "-c", "-n", "-p", str(self.session / "disk0.abrd")], capture_output=True, text=True, check=True
        ).stdout

        self.assertIn(f"user:{_uid()}:r--", shown)
        self.assertIn("mask::r--", shown)

    def test_an_item_this_server_does_not_own_fails_the_lock_by_name(self) -> None:
        posix_acl.open_session(self.session, SHARE)
        self.write_as_samba(self.session / "disk0.abrd")

        with patch.object(posix_acl.os, "geteuid", return_value=os.geteuid() + 1), self.assertRaises(
            PosixAclError
        ) as raised:
            posix_acl.lock_session(self.session, SHARE)

        message = str(raised.exception)
        self.assertTrue(message.startswith(f"The session is not locked: {self.session}: it belongs to "))
        self.assertIn(f"; {self.session / 'disk0.abrd'}: it belongs to ", message)

    def test_an_unknown_share_account_is_named(self) -> None:
        with self.assertRaisesRegex(PosixAclError, "there is no system account abr-smb-nobody9 on this server"):
            posix_acl.open_session(self.session, "abr-smb-nobody9")


class RepositoryFolderTests(_AclCase):
    def test_protecting_a_folder_locks_every_session_in_it_and_what_is_made_later(self) -> None:
        (self.session / "disk0.abrd").write_bytes(b"x")
        os.chmod(self.session / "disk0.abrd", 0o640)

        changed = posix_acl.protect_tree(self.root, SHARE)

        self.assertEqual(changed, 4)
        self.assertEqual(self.share_rights(self.root), RX)
        self.assertEqual(self.share_rights(self.session / "disk0.abrd"), READ)
        later = self.chain / "task-2"
        later.mkdir()
        self.assertEqual(self.share_rights(later) & WRITE, 0)
        self.assertEqual(posix_acl.protect_tree(self.root, SHARE), 0)

    def test_releasing_a_folder_leaves_it_as_it_was_before_with_sessions_written_while_protected(self) -> None:
        before = {path: _mode(path) for path in (self.root, self.chain)}
        posix_acl.protect_tree(self.root, SHARE)
        posix_acl.open_session(self.session, SHARE)
        self.write_as_samba(self.session / "disk0.abrd")
        posix_acl.lock_session(self.session, SHARE)

        posix_acl.release_tree(self.root, SHARE)

        self.assertEqual({path: _mode(path) for path in before}, before)
        self.assertEqual((_mode(self.session), _mode(self.session / "disk0.abrd")), (0o2750, 0o640))
        for path in (self.root, self.chain, self.session, self.session / "disk0.abrd"):
            self.assertIsNone(posix_acl.access_acl(path).get(USER, _uid()))
        self.assertIsNone(posix_acl.default_acl(self.root))

    def test_releasing_a_folder_keeps_the_group_to_what_the_lock_left_it(self) -> None:
        os.chmod(self.chain, 0o770)
        os.chmod(self.session, 0o770)
        disk = self.session / "disk0.abrd"
        self.write_as_samba(disk)
        os.chmod(disk, 0o660)
        posix_acl.protect_tree(self.root, SHARE)

        posix_acl.release_tree(self.root, SHARE)

        self.assertEqual(_mode(self.chain), 0o750)
        self.assertEqual((_mode(self.session) & 0o777, _mode(disk)), (0o750, 0o640))
        for path in (self.chain, self.session, disk):
            self.assertIsNone(posix_acl.access_acl(path).get(MASK))

    def test_releasing_keeps_the_entries_of_other_accounts_within_what_the_lock_left_them(self) -> None:
        os.chmod(self.session, 0o770)
        other = posix_acl.access_acl(self.session).setting(USER, RWX, OTHER_UID).setting(MASK, RWX)
        os.setxattr(self.session, posix_acl.ACCESS, other.blob())
        posix_acl.protect_tree(self.root, SHARE)

        posix_acl.release_tree(self.root, SHARE)

        released = posix_acl.access_acl(self.session)
        self.assertEqual(released.get(USER, OTHER_UID).perm, RWX)
        self.assertEqual(released.get(MASK).perm, RX)
        self.assertIsNone(released.get(USER, _uid()))

    def lost_and_found(self, parent: Path) -> Path:
        lost = parent / "lost+found"
        lost.mkdir(mode=0o700)
        (lost / "#12").write_bytes(b"x")
        return lost

    def mounted_at(self, *roots: Path):
        return patch.object(posix_acl.os.path, "ismount", side_effect=lambda path: Path(path) in roots)

    def refusing(self, name: str):
        write = posix_acl._write

        def refuse(path, which, acl):
            if Path(path).name == name:
                raise PosixAclError(f"cannot change the ACL of {path}: it belongs to root")
            return write(path, which, acl)

        return patch.object(posix_acl, "_write", side_effect=refuse)

    def test_the_lost_and_found_of_a_file_system_whose_root_is_the_repository_is_left_out(self) -> None:
        lost = self.lost_and_found(self.root)
        (self.session / "disk0.abrd").write_bytes(b"x")

        with (
            self.mounted_at(self.root),
            patch.object(posix_acl.os, "geteuid", return_value=os.geteuid() + 1),
            patch.object(posix_acl.os, "access", side_effect=lambda path, mode: Path(path) != lost),
            self.refusing("lost+found"),
            self.refusing("#12"),
        ):
            items = [path for path, _folder in posix_acl._items(self.root)]
            changed = posix_acl.protect_tree(self.root, SHARE)
            released = posix_acl.release_tree(self.root, SHARE)

        self.assertNotIn(lost, items)
        self.assertNotIn(lost / "#12", items)
        self.assertIn(self.session / "disk0.abrd", items)
        self.assertEqual((changed, released), (4, 4))
        self.assertIsNone(posix_acl.access_acl(lost).get(USER, _uid()))
        self.assertIsNone(posix_acl.default_acl(lost))
        self.assertEqual(_mode(lost), 0o700)

    def test_a_lost_and_found_the_file_system_did_not_make_is_protected_like_any_folder(self) -> None:
        cases = {
            "repository not at the root of its file system": (self.root, (), True, False),
            "lost+found of this server's account": (self.root, (self.root,), False, False),
            "below the root of the file system": (self.chain, (self.root,), True, False),
            "lost+found of another account this server may open": (self.root, (self.root,), True, True),
        }
        for case, (parent, roots, foreign, readable) in cases.items():
            with self.subTest(case):
                lost = self.lost_and_found(parent)
                euid = os.geteuid() + 1 if foreign else os.geteuid()
                with (
                    self.mounted_at(*roots),
                    patch.object(posix_acl.os, "geteuid", return_value=euid),
                    patch.object(posix_acl.os, "access", side_effect=lambda path, mode, lost=lost, readable=readable: readable or Path(path) != lost),
                ):
                    items = [path for path, _folder in posix_acl._items(self.root)]
                    with self.refusing("lost+found"), self.assertRaisesRegex(PosixAclError, "lost\\+found: it belongs to root"):
                        posix_acl.protect_tree(self.root, SHARE)

                self.assertIn(lost, items)
                self.assertIn(lost / "#12", items)
                posix_acl.release_tree(self.root, SHARE)
                shutil.rmtree(lost)

    def test_a_lost_and_found_that_is_a_link_or_a_file_is_no_folder_of_the_file_system(self) -> None:
        target = self.base / "elsewhere"
        target.mkdir()
        for case, make in {"link": lambda lost: lost.symlink_to(target), "file": lambda lost: lost.write_bytes(b"x")}.items():
            with self.subTest(case):
                lost = self.root / "lost+found"
                make(lost)
                with self.mounted_at(self.root), patch.object(posix_acl.os, "geteuid", return_value=os.geteuid() + 1):
                    self.assertFalse(posix_acl._file_system_folder(lost))
                    items = [path for path, _folder in posix_acl._items(self.root)]
                self.assertEqual(lost in items, case == "file")
                lost.unlink()

    def test_a_file_system_without_acls_is_refused_by_name(self) -> None:
        refusal = OSError(errno.EOPNOTSUPP, "Operation not supported")
        with patch.object(posix_acl.os, "setxattr", side_effect=refusal), self.assertRaises(PosixAclError) as raised:
            posix_acl.check_support(self.root)

        self.assertIn("does not keep POSIX ACLs (ext4 and XFS do, ZFS with acltype=posixacl)", str(raised.exception))
        self.assertEqual(list(self.root.glob(".abr-acl-check-*")), [])


class PassageTests(_AclCase):
    def test_the_share_account_may_pass_through_the_folders_above_that_others_may_not(self) -> None:
        middle, opened = self.base / "middle", self.base / "middle" / "open"
        root = opened / "repository"
        root.mkdir(parents=True)
        os.chmod(middle, 0o750)
        os.chmod(opened, 0o755)

        with open_above(self.base):
            granted = posix_acl.grant_passage(root, SHARE)

        self.assertEqual(granted, [str(middle), str(self.base)])
        for parent in (middle, self.base):
            self.assertEqual(self.share_rights(parent), EXECUTE)
        self.assertIsNone(posix_acl.access_acl(opened).get(USER, _uid()))
        posix_acl.revoke_passage(granted, SHARE)
        for parent in (middle, self.base):
            self.assertIsNone(posix_acl.access_acl(parent).get(USER, _uid()))

    def test_giving_and_taking_passage_keeps_the_entries_of_other_accounts(self) -> None:
        theirs = posix_acl.Acl.of_mode(0o750).setting(USER, EXECUTE, OTHER_UID).setting(MASK, RX)
        posix_acl._write(self.base, posix_acl.ACCESS, theirs)

        with open_above(self.base):
            granted = posix_acl.grant_passage(self.root, SHARE)
        given = posix_acl.access_acl(self.base)
        posix_acl.revoke_passage(granted, SHARE)

        self.assertEqual((given.get(USER, OTHER_UID).perm, given.get(USER, _uid()).perm), (EXECUTE, EXECUTE))
        self.assertEqual(posix_acl.access_acl(self.base), theirs)
        self.assertEqual(_mode(self.base), 0o750)

    def test_a_folder_of_another_owner_that_others_may_not_pass_is_refused_with_the_command(self) -> None:
        closed = self.base
        os.chmod(closed, 0o750)
        real_stat = os.stat

        def stat_as_root(path, *args, **kwargs):
            status = real_stat(path, *args, **kwargs)
            if Path(path) == closed:
                return os.stat_result((status.st_mode, *status[1:4], 0, *status[5:]))
            return status

        with patch.object(posix_acl.os, "stat", side_effect=stat_as_root), self.assertRaises(PosixAclError) as raised:
            posix_acl.grant_passage(self.root, SHARE)

        self.assertIn(f"may not pass through {closed}, which belongs to root", str(raised.exception))
        self.assertIn(f"setfacl -m u:{SHARE}:x {closed} as root", str(raised.exception))
        self.assertIsNone(posix_acl.access_acl(closed).get(USER, _uid()))


class _Samba:
    """smbclient against a protected share, run by this test's account: each operation is allowed only when the share
    account's ACL entries allow it, and is then done on the folder as Samba would, with its create masks."""

    def __init__(self, root: Path, *, force_user: bool = False, refuse_writes: bool = False) -> None:
        self.root = root
        self.force_user = force_user
        self.refuse_writes = refuse_writes
        self.done: list[str] = []

    def may(self, path: Path, bits: int) -> bool:
        if self.force_user:
            return True
        for folder in [self.root, *reversed(path.parents)]:
            if self.root in folder.parents or folder == self.root:
                if folder != path and not posix_acl.access_acl(folder).rights_of(_uid()) & EXECUTE:
                    return False
        return posix_acl.access_acl(path).rights_of(_uid()) & bits == bits

    def __call__(self, commands: str) -> str | None:
        for command in commands.split(";"):
            verb, *names = [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', command)]
            refusal = self.run(verb, names)
            if refusal:
                return f"NT_STATUS_ACCESS_DENIED {verb}"
            self.done.append(verb)
        return None

    def run(self, verb: str, names: list[str]) -> bool:
        def local(name: str) -> Path:
            return self.root.joinpath(*name.split("\\"))

        target = local(names[-1] if verb in ("put", "mkdir", "del", "rmdir") else names[0])
        writes = self.may(target.parent, WRITE | EXECUTE) and not self.refuse_writes
        if verb == "put":
            if target.exists():
                if not self.may(target, WRITE) or self.refuse_writes:
                    return True
            elif not writes:
                return True
            descriptor = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o660)
            os.write(descriptor, Path(names[0]).read_bytes())
            os.close(descriptor)
        elif verb == "mkdir":
            if not writes:
                return True
            target.mkdir(mode=0o770)
        elif verb == "get":
            if not self.may(target, READ):
                return True
            Path(names[1]).write_bytes(target.read_bytes())
        elif verb in ("del", "rmdir"):
            if not writes:
                return True
            target.rmdir() if verb == "rmdir" else target.unlink()
        elif verb == "rename":
            if not writes:
                return True
            target.rename(local(names[1]))
        return False


class ProbeTests(_AclCase):
    def setUp(self) -> None:
        super().setUp()
        posix_acl.protect_tree(self.root, SHARE)

    def test_a_protected_share_passes_and_the_probe_is_removed(self) -> None:
        samba = _Samba(self.root)

        report = posix_acl.probe_share(self.root, SHARE, samba)

        self.assertIsNone(report.left)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["web"])
        self.assertEqual(samba.done, ["put", "mkdir", "get"])

    def test_a_share_samba_still_serves_as_this_servers_account_is_refused(self) -> None:
        with self.assertRaises(ProbeFailed) as raised:
            posix_acl.probe_share(self.root, SHARE, _Samba(self.root, force_user=True))

        self.assertIn("can write into the repository's folder", str(raised.exception))
        self.assertIn("(force user)", str(raised.exception))
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["web"])

    def test_a_share_that_cannot_write_into_an_open_session_names_the_samba_settings(self) -> None:
        with self.assertRaises(ProbeFailed) as raised:
            posix_acl.probe_share(self.root, SHARE, _Samba(self.root, refuse_writes=True))

        self.assertIn("cannot write into a session opened for it (NT_STATUS_ACCESS_DENIED put)", str(raised.exception))
        self.assertIn("without force user and with inherit acls = yes", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
